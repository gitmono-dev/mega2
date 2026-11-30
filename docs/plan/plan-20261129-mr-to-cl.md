# mr 遗留清理计划（2026-11-29）

**模板版本：** v2.6；依据 [`plan-template.md`](plan-template.md)。文件名 `plan-20261129-mr-to-cl.md` 使用 v2.6 的后缀（`mr`、`to`、`cl` 三个小写词）。同日不带后缀的 `plan-20261129.md` 是另一份计划，本文件不修改它。源码核对日期 2026-11-29。版本面 `Cargo.toml` 的 `version` = `0.44.3`（一处）。

本文只规划任务，不宣称实现完成。落地时每个任务都必须先刷新源码锚点，再按任务卡验收。

## 文档职责

本文清除 mega 移植残留的 merge request（`mr`）名字，使仍在生效的标识符与授权契约使用 changelist（`cl`）。目标是四张可独立恢复的卡：非持久化 Rust 标识符、`mega_cl` 上遗留索引名、Cedar action 词、`/.mega_cedar.json` 的读兼容。

### 适用范围

- `src/callisto/entity_ext/mega_conversation.rs` 的 SeaORM relation 名。
- `src/contract/policy/guard/cedar_guard.rs` 的局部变量名。
- 新迁移 `m20261129_<序号>_rename_idx_mr_path_link`。序号在开工时取 `migrations()` 最后一项之后的下一个号，不使用 `000600`。同时改 `src/jupiter/migration/mod.rs` 的注册与后缀断言。
- Cedar schema、编译进二进制的策略、`guarded_endpoints.json`、`ActionEnum`、队列审批动作字符串、CI `write` 映射、`/.mega_cedar.json` 的段名与实体类型。
- 随附文档：`docs/errors.md`、`docs/errors.en.md`、`docs/refactoring/contract.md`。

### 非目标

- 不改已发布迁移文件的任何字节，包括注释。新装和 `Migrator::refresh` 仍按旧文件重放。
- 不删除 `mega_cl(path, link)` 复合唯一索引，也不重建它。`idx_mega_cl_link_unique` 保持不动。
- 不把旧 action 字符串做成求值别名。不改 HTTP 路径，路径已经是 `/cl/...`。
- 不在启动路径重写已存在的 `/.mega_cedar.json`。不改写 git 历史。
- 不修改 `generate_entity` 里的历史拼写 `matainer`（既有 DEFER，不是本计划的轴）。
- 不修改 `/.cedar/policies.cedar` 的 `code:review` 模板。那份文件不是这四个 Cedar action。
- 不新增 SeaORM 迁移锁，不改 `runner.rs` 的重试条件。
- 不清理 `docs/plan/` 历史计划里的旧名字。那些文件是当时的记录。

### 成功定义

- 生产源码里，非历史迁移中的 `MegaMr`、`mr_link`、`MergeRequest` action 名和 schema 实体名改为本计划 ADR 规定的新名。
- 可改名时复合唯一索引保持同一个 OID，只改名。锁超时、权限不足或目录身份不符时，`up` 仍成功，索引不被删除、不被重建。
- 只含 `merge_requests` 的既有 `/.mega_cedar.json` 仍能建成授权快照。新生成的文件只写 `changelists`。两段内容冲突时不安装新快照。
- 四张卡各自 review、patch 发布，且发布动作串行。计划完成时四张卡均为 `Lifecycle=done` 且 `Acceptance=complete`。

## 事实基线

> 行号在开工当天刷新。下表核对日为 2026-11-29。

| 类别 | 当前事实 | 证据 |
|---|---|---|
| 代码入口 | 服务经 `AppContext` 调用 `database_connection`，后者执行 `apply_migrations(..., false)`，即 `Migrator::up`，不是 `refresh`。只读连接不跑迁移 | `src/context/mod.rs:90`；`src/jupiter/storage/init.rs:34-52`、`src/jupiter/storage/init.rs:66-80` |
| 数据/状态 | 现行表是 `mega_cl`。复合唯一索引名仍是 `idx_mr_path_link`。另有 `idx_mega_cl_link_unique(link)` | `src/jupiter/migration/m20250605_013340_alter_mega_mr_index.rs:14-22`；`src/jupiter/migration/m20260815_000000_unique_mega_cl_link.rs:22`、`:129` |
| CLI 命令 | 无新命令 | N/A：本计划不改 CLI |
| HTTP API | CL 路由仍是 `/cl/...`。CI `write` 映射到 action 字符串 `editMergeRequest` | `src/api/router/cl_router.rs:565-567`；`src/contract/policy/guard/guarded_endpoints.json:5-18` |
| 配置项 | 无新配置项 | N/A |
| 错误类型 | 不新增 `MegaError` 变体。授权重建失败沿用 `BuilderError` 与 dirty 快照 | `src/contract/policy/entitystore.rs:221-256` |
| 迁移 | 已注册末尾是 `m20261129_000500_github_sync_intent`。SeaORM 2.0.2 在库里有二进制不认识的 `version` 时，`get_migration_with_status` 返回错误，旧二进制无法启动 | `src/jupiter/migration/mod.rs:171`、`:379`、`:1388-1391`；`sea-orm-migration-2.0.2` `src/migrator/exec.rs:52-85` |
| 文档 | 错误契约和重构说明仍写 `editMergeRequest` / `approveMergeRequest` / `merge_requests` | `docs/errors.md:90-92`；`docs/refactoring/contract.md:166`、`:247` |
| 测试 | 迁移后缀断言在 `import_repo_alias_rows_canonicalized`。策略测试在 `contract::policy`。另：开工实测 `origin/main` 存量 `m20261124_000100_add_cl_ci_check_columns` 的 `#[cfg(test)]` 单测硬编码 `all_migrations.len() - 1` 且误用已迁移模板库 `test_db_connection` 阻断 `cargo test --all`，已在独立非 MRCL 前置提交 `73618d4` 里仅修该 `#[cfg(test)]` 用例（零 DDL/`up`/`down`/注释改动），不进任何 MRCL 写集 | `src/jupiter/migration/mod.rs:1355-1397`；`src/contract/policy/mod.rs`；`src/jupiter/migration/m20261124_000100_add_cl_ci_check_columns.rs:238-307` |
| 工作区前置 | 迁移与策略集成测试需要 `.env.test` 与测试栈 Postgres。本计划成稿不启动该栈 | `.env.test.example`；`docker/docker-compose.test.yml` |
| 外部参照 | 无 Mega pin。本计划只清理本仓已落地的残留，不对照 Mega 浮动 `main` | N/A |

### 当前缺口

| ID | 缺口 | 影响 | 证据 | 计划动作 |
|---|---|---|---|---|
| GAP-01 | relation 枚举仍叫 `MegaMr`，实际 `belongs_to` `mega_cl` | 阅读者会以为还有 `mega_mr` 表。无运行时协议影响 | `src/callisto/entity_ext/mega_conversation.rs:11-27` | MRCL-01 |
| GAP-02 | `cedar_guard` 用局部名 `mr_link` 解析已经是 CL 的路径 | 无持久化影响。同文件会被 MRCL-03 修改，必须先改完局部名 | `src/contract/policy/guard/cedar_guard.rs:76-126` | MRCL-01 |
| GAP-03 | 表改名后索引名仍是 `idx_mr_path_link` | 目录名与表现实不一致。应用 SQL 不按此名查询 | `m20250605_013340_alter_mega_mr_index.rs:17`；`m20250930_024736_mr_to_cl.rs:8-15` | MRCL-02 |
| GAP-04 | 新迁移版本一旦写入 `seaql_migrations`，不含该版本的已部署二进制在下次启动失败 | 滚动升级时不能再拉起旧二进制。正在运行的旧进程不受影响 | `exec.rs:74-82`；`init.rs:48` | MRCL-02 |
| GAP-05 | Cedar 实体、四个 action、JSON 段名仍是 MergeRequest | 与 CL 产品名不一致。段名写在每个仓库 main 的 `/.mega_cedar.json` 里，缺字段会使反序列化失败并把快照标脏 | `mega.cedarschema:11-27`；`mega_policies.cedar:13-61`；`entitystore.rs:33`、`:320`；`entitystore.rs:221-256` | MRCL-03、MRCL-04 |

## 与其它计划的关系

| 计划/文档 | 关系 | 本计划处理 |
|---|---|---|
| `plan-long.md` | 无对应 PT/SB | 不改 `plan-long.md`。完成判据里该项为 N/A |
| `plan-20261129.md` | 同日计划。TRB-01 原占用 `m20261129_000600`，2026-11-30 已改版为动态 `m<new>_trace_typed_objects.rs`（仍未启动，写集含 `mod.rs`） | 不修改该文件。2026-11-30 经用户授权豁免 `DEP-MRCL-SLOT` 推进 MRCL-02，仍不占用 `000600` |
| `plan-20260812.md` | 历史记录了 `idx_mr_path_link` 与 `approveMergeRequest` | 不回改历史计划 |
| `docs/refactoring/contract.md` | 授权契约说明 | MRCL-03 改 action 名。MRCL-04 改段名 |
| `AGENTS.md` / `README.md` | 工程约束 | 遵守。不改这两个文件 |

## 评审结论与修订记录

| 维度 | 结论 | 修订动作 |
|---|---|---|
| 合理性 | 值得做。残留名会让后续修改误以为还有 MR 表或 MR 授权模型 | 只改仍生效的名字 |
| 可行性 | 四张卡都可独立交给 Agent | 按行为轴拆开 |
| 任务卡粒度 | 四张卡均为 S 或 M，无 L/XL，无未登记的合并发布 | 见粒度审计表 |
| 依赖与顺序 | `MRCL-01 -> MRCL-03 -> MRCL-04`。`DEP-MRCL-SLOT -> MRCL-02`。发布串行 | 见实施顺序 |
| 完整性 | 迁移、ACL 读兼容、文档、回滚都在对应卡内 | 不另拆测试卡或文档卡 |
| 安全性 | 冲突的 ACL 段 fail-closed。索引身份不符不改别的对象，也不因此让 `up` 失败 | ADR-MRCL-02、ADR-MRCL-03 |
| 功能正确性 | action 的许可集合不变，只改名字。未知 action 仍落成 `UnprotectedRequest` | MRCL-03 禁止旧名别名 |
| 接口兼容 | HTTP 路径与状态码不变。OpenAPI 描述文本和 CI 内部 action 字符串改变。已存 ACL 继续可读 | MRCL-03 |
| 数据流与控制流 | 索引改名与 `seaql_migrations` 行在 SeaORM 的同一迁移事务里。两个新实例同时看到 pending 时，后提交者可能在版本主键上失败，需要重启，runner 不重试该错误 | 发布说明要求先起一个实例 |
| 性能与容量 | 索引改名不重写索引。ACL 解析仍是单次 JSON 遍历 | 见性能摘要 |
| 可靠性与容错 | 旧二进制在版本行写入后不能启动。这是既有 SeaORM 行为，不是本计划新增的 down 入口能撤销的 | MRCL-02 标 `forward-only` |
| 可维护性 | 授权词以 schema、策略和 `ActionEnum` 为事实源。ACL 段名以 `entitystore` 的读写为事实源 | 不在 handler 里复制第三套名字 |

### 修订历史

| 日期 | 触发 | 变更内容 | 原卡 → 新卡 | 受影响的引用 |
|---|---|---|---|---|
| 2026-11-29 | 成稿 | 初稿。三张独立发布卡 | N/A → MRCL-01、MRCL-02、MRCL-03 | 实施顺序、粒度审计表、追溯表、测试矩阵、里程碑 |
| 2026-11-29 | 模板升到 v2.6 | 声明本文件名符合同日后缀规则 | 无卡号变化 | 版本行 |
| 2026-11-29 | R1 FAIL | 拆出 ACL 卡。索引改名失败不阻断启动。登记 TRB-01 与 megaui tag | MRCL-03 → MRCL-03、MRCL-04 | 实施顺序、依赖表、审计表、追溯表、里程碑、风险、Review log |
| 2026-11-29 | R2 FAIL | digest 不改写旧段。allowlist 列出既有测试文件。权限不足单独成条 | 无卡号变化 | ADR-MRCL-02、MRCL-02 AC、MRCL-04 AC、发布窗口 |
| 2026-11-29 | R3 FAIL | ADR 与 MRCL-04 对齐。保存点增加 `42P01`。守卫改成单次 `rg` 与允许清单子集 | 无卡号变化 | ADR-MRCL-03、ADR-MRCL-02、三张卡的 Verification、Phase 1、DEP-MRCL-TAG |
| 2026-11-29 | R4 FAIL | `rg` 覆盖整个 `src/callisto`。生产区段与测试分开。改名前持锁重验 OID | 无卡号变化 | ADR-MRCL-02、MRCL-01 Verification、MRCL-03 AC 与 Verification |
| 2026-11-30 | 现状核对（ER-10 前置 CI 阻断） | 记录非 MRCL 独立前置修复：`origin/main` 既有 `github_sync` clippy 报错（`dfd508e`）与 `m20261124_000100_add_cl_ci_check_columns.rs` 的 `#[cfg(test)]` 回归修复（`73618d4`，零 DDL/`up`/`down`/注释改动，不进 MRCL 写集，GC-MRCL-01 对所有 MRCL 卡保持不变） | 无卡号变化 | 事实基线、Review log |
| 2026-11-30 | 用户授权推进 MRCL-02（`DEP-MRCL-SLOT` 豁免） | `docs/plan/plan-20261129.md#TRB-01` 已改版弃用硬编码 `000600`（改用动态 `m<new>_trace_typed_objects.rs`）；用户明确指令直接推进 `MRCL-02`。`MRCL-02` 以 `m20261129_000700_rename_idx_mr_path_link` 注册在当前 `migrations()` 末尾（`m20261128_000100_drop_bot_tables` 之后，严格大于既有最大时间戳 `m20261129_000500` 且不占用 `000600`）；同步调整 `mod.rs` 中既有 `BRH-11` 的 `drop_bot_tables_is_last` 断言为紧随 `m20261129_000500_github_sync_intent`（保留函数名兼容 BRH `--exact` 过滤） | 无卡号变化 | 依赖登记表、MRCL-02、Review log |

## 已决议设计决策

实现时若需偏离本节，必须先修改计划并说明原因。

### ADR-MRCL-01: 非持久化标识符单独成卡

- **Status:** Accepted
- **Context:** `MegaMr` 与 `mr_link` 不进数据库、不进 HTTP、不进 Cedar 求值。`cedar_guard.rs` 还会被授权词卡修改。
- **Decision:** MRCL-01 只改这两个 Rust 名。MRCL-03 在其后修改同一文件的 action 字符串与测试。
- **Alternatives considered:** 并入 MRCL-03。拒绝理由：relation 改名失败时不应撤回授权契约；并入迁移卡会把无 schema 的改动绑进 `forward-only`。
- **Consequences:** 两卡的实现写集在 `cedar_guard.rs` 相交，只能串行，不能并发。
- **Revisit when:** 不再需要。

### ADR-MRCL-02: 索引只改名，并且不得阻断启动

- **Status:** Accepted
- **Context:** PostgreSQL 在 `ALTER TABLE RENAME` 时不改索引名。应用不按索引名查询。`Migrator::up` 失败会让新进程无法完成 `database_connection`。
- **Decision:** 新迁移以 `to_regclass('mega_cl')` 找到本会话能看见的那张表，再按 `pg_index.indrelid` 核对索引。事务一开始就 `SET LOCAL lock_timeout = '3s'`，这个值保持到迁移事务结束，并且发生在 `SAVEPOINT` 之前。初次目录查核时就记下原索引的 OID，这个 OID 在等锁期间不得改成别的值。取 `mega_cl` 的 `SHARE UPDATE EXCLUSIVE` 锁、按这个原 OID 重读、以及 `ALTER INDEX` 都放在同一个 `SAVEPOINT` 里。取锁本身如果遇到 `55P03` 或 `42501`，同样 `ROLLBACK TO SAVEPOINT` 并返回成功，不能在进入保存点之前把事务打坏。锁拿到之后只按等锁前记下的那个 OID 读 `pg_class.relname` 与 `indrelid`。原 OID 已不在，或它的名字已不是旧名，或所属表已不是 `mega_cl` 时，不改名并返回成功。不得改用等锁期间出现的同名新 OID。否则在同一保存点内用 schema 限定该原 OID 当前的名字执行一次 `ALTER INDEX`。释放保存点之前，确认新名字 `idx_mega_cl_path_link` 指向的 OID 就是这个原 OID。若不是，`ROLLBACK TO SAVEPOINT` 并返回成功，撤销这次改名。表锁挡不住另一事务在重验之后把原索引改走、再让别的对象占用旧名。保存点内出现 `55P03`、`42501`、`42P07` 或 `42P01` 时同样 `ROLLBACK TO SAVEPOINT` 并返回成功。`42P01` 是来源索引已不存在。`42P07` 是目标名已被占用。不把 `42704` 当作来源消失。其它错误仍让 `up` 失败。身份不符时不执行 `ALTER`，直接返回成功。不 `DROP`、不 `CREATE`。非 PostgreSQL 返回错误。不使用 `current_schema()` 当作唯一锚点。版本行一旦写入，被跳过的改名不会自动重试。
- **Alternatives considered:** 身份不符就 `RAISE EXCEPTION`。拒绝理由：纯改名不应让已部署集群起不来。`DROP` 后 `CREATE`。拒绝理由：会重写索引并改变 OID。
- **Consequences:** 错误对象占用目标名时，索引保持旧名，服务仍启动。操作者须看 NOTICE。生产回滚不是 `down`。已提交之后，回滚底线是含本迁移名的二进制。
- **Revisit when:** 需要强制每个库都完成改名时，另立计划，不得把本卡改成失败即退出。

### ADR-MRCL-03: 授权词一次改完，已存 ACL 继续可读

- **Status:** Accepted
- **Context:** action 名只存在于编译进二进制的 schema、策略、端点表和调用点。每个进程用自己的策略求值。段名 `merge_requests` 写在仓库内的 `/.mega_cedar.json`。`Inner` 没有 `#[serde(default)]`，缺段会反序列化失败，`swap_inner` 会把快照标脏。
- **Decision:** 授权词与 ACL 段分成两张卡。MRCL-03 只改编译进二进制的 action 名，回滚模式 `revert`。MRCL-04 把实体改成 `ChangeList`，段名的写入改成 `changelists`，回滚模式 `forward-only`。读兼容只做在 `EntityStore` 的反序列化。两段都在时先比较原始 JSON。相等则取一份，再把 `MergeRequest::` 换成 `ChangeList::`，即使两段都含旧 UID 也成功。只有 `changelists` 段且含 `MergeRequest::` 才失败。只有旧段时做前缀转换后成功。`authz_audit` 的 digest 按文件里的实际段名和 UID 计算，不先把旧段改成新段。因此未改动的旧 ACL 对升级前核准的 baseline 仍然是 `Match`。`generate_entity` 只写 `changelists`。已有 main ref 的启动不重写 ACL。
- **Alternatives considered:** 永久双写两个段。拒绝理由：新文件会继续留下旧名，不符合本次清理。只改代码、不接受旧段。拒绝理由：已部署仓库的 main 会在新进程上重建失败。保留旧 action 别名。拒绝理由：端点表漏改时会静默继续用旧策略名，无法被零命中守卫抓住。
- **Consequences:** 滚动期间不得提交一份只有 `changelists` 的 `/.mega_cedar.json`，否则仍在运行的旧进程下次重新加载会失败。新仓库初始化会写出新段，因此新仓库不要交给旧二进制。
- **Revisit when:** 所有已部署二进制都含 MRCL-03，且确认没有进程再读旧段之后，可以另立计划删除旧段读取。那不是本计划的卡。

## 全局工程约束

以下约束对本文所有任务生效。模板 GC-01..GC-12 全部继承，不削弱。本计划补充：

- **GC-MRCL-01:** 不得修改任何已发布迁移文件的字节。
- **GC-MRCL-02:** 索引改名迁移的 `up` 在锁超时、权限不足或目录身份不符时必须成功返回。不得删除或重建索引。可改名时才 `RENAME`。PostgreSQL 错误会中止当前事务，因此 `ALTER INDEX` 必须放在 `SAVEPOINT` 内，失败时 `ROLLBACK TO SAVEPOINT` 后再返回成功。
- **GC-MRCL-03:** 空库初始化可以继续调用 `generate_entity`。`init_monorepo` 在 main ref 已存在时必须保持跳过，不得改写已有 `/.mega_cedar.json`。
- **GC-MRCL-04:** 不得把 `createMergeRequest`、`editMergeRequest`、`deleteMergeRequest`、`approveMergeRequest` 注册为新 action 的别名。

模板 GC-07 中「Cedar guard 当前使用硬编码 permit-all」不是本仓 2026-11-29 的事实。现行求值使用 `mega_policies.cedar`。本计划不把 permit-all 当作验收前提。

## 执行检查必备需求（强制）

全文执行模板 ER-01..ER-13，以 `plan-template.md` 正文为准。本计划特化：

- 版本面开工时仍核对只有 `Cargo.toml` 一处 `version`。当前值为 `0.44.3`。
- 包名用 `-p mega2`。
- VCS 用 Libra。禁止 `git` 与 `--force`。
- 四张卡都是独立发布卡，各自执行完整 C 组。每张卡的 D 组都登记下面三项，成功判据都是该 job 的 conclusion 为 success。2026-11-29 核对：
  - `push` 到 `main`：`.github/workflows/repository-gates.yml` 的 `linux`。无路径过滤。
  - `push` 到 `main` 且改动落在 `src/**` 或 `Cargo.toml`：`.github/workflows/mono-engine-deploy.yml` 的 `build-and-push`。四张卡都改 `src/**`，所以都适用。
  - 推送版本 tag：`.github/workflows/docker.yml` 的 `release-gate`、`build`、`docker`。`release-gate` 要求 `gitmono-dev/megaui` 的同名 tag 指向其已通过 `ci.yml` 的 `main` HEAD。未实际打 tag 之前不得把这三项记为通过。
- 迁移卡的生产恢复是前滚，不在生产调用 `down`。`down` 只为测试与 `refresh` 存在。

## 实施顺序

- `MRCL-01 -> MRCL-03 -> MRCL-04`
- `DEP-MRCL-SLOT -> MRCL-02`

实现阶段 `MRCL-01` 与 `MRCL-02` 可以并发，但 MRCL-02 原需等 DEP-MRCL-SLOT 解除（2026-11-30 已获用户授权豁免，见依赖登记表）。`MRCL-03` 等 `MRCL-01`。`MRCL-04` 等 `MRCL-03`。发布阶段四张卡串行：01、02、03、04。若 MRCL-02 仍被 DEP 挡住，01 与 03 仍可先发布。

### 依赖登记表

| ID | direction | 类型 | 对象 | Owner | 产物与可用性判据 | 证据 | 超时与失败策略 |
|---|---|---|---|---|---|---|---|
| DEP-MRCL-SLOT | incoming | 跨计划 | `plan-20261129.md#TRB-01` | 该计划的发布者 | `src/jupiter/migration/mod.rs` 上 TRB-01 的注册已进入 `main`，或该计划书面改掉 `m20261129_000600_trace_typed_objects` 并不再把 `mod.rs` 当作未发布写集（**2026-11-30 已获用户明确授权豁免**：`plan-20261129.md#TRB-01` 已改用动态 `m<new>_trace_typed_objects.rs` 且仍未开工） | `docs/plan/plan-20261129.md` `TRB-01` 节（`m<new>_trace_typed_objects.rs`） | 原策略为保持 `blocked`；用户 2026-11-30 批准豁免后推进 MRCL-02，仍严格遵守「读取当前 `migrations()` 末尾、使用严格更大的时间戳、不占用 `000600`」 |
| DEP-MRCL-TAG | incoming | 外部仓库 | `gitmono-dev/megaui` 同名版本 tag | 本计划的单一发布者 | 顺序固定：① 推任何 tag 之前，mega2 当前 `main` HEAD 的 `repository-gates.yml` `linux` 与 megaui 当前 `main` HEAD 的 `ci.yml` 都是 success。② 在这两个 HEAD 上创建同名标注 tag，并在本地核对指向。③ 推送两个远端 tag，再核对它们仍指向这两个 HEAD。④ 然后才 `gh release create`。镜像构建只在 `release-gate` 成功之后 | `AGENTS.md` 双仓同版本发布；`.github/workflows/docker.yml:19-35`、`:122` | 任一步失败则不创建 GitHub Release、不推镜像。对方 tag 补上后重跑 `release-gate`。不因此把实现标成完成。不得用「tag 未触发」把 Docker 门结案 |

### 发布分组与并发窗口

无 `REL-*`。不适用 G-08、G-12、G-13。用户没有要求整份计划只发布一个 patch。四张卡各自 patch。

**并发声明:** `MRCL-01` 与 `MRCL-02` 的实现写集不相交。`MRCL-02` 与 `plan-20261129.md` 的 TRB-01 都要改 `src/jupiter/migration/mod.rs`，原通过 DEP-MRCL-SLOT 串行（2026-11-30 已获用户授权豁免，见依赖登记表）。`MRCL-03` 与 `MRCL-01` 都改 `cedar_guard.rs`。`MRCL-04` 与 `MRCL-03` 都改 `mega.cedarschema` 与 `src/contract/policy/mod.rs`。这两对用依赖边串行。

**发布者:** 执行本计划的单一 Agent。禁止第二个 Agent 同时 bump 或推送。

**发布窗口顺序:** `MRCL-01`，然后 `MRCL-02`，然后 `MRCL-03`，然后 `MRCL-04`。若 MRCL-02 仍被 DEP-MRCL-SLOT 挡住，可以先发布 01 与 03，但 04 仍必须在 03 之后，02 插在它解除依赖之后、且不与其它卡同时 bump。同一时刻只允许一张卡处于「已 bump 未完成推送」。每一张卡的 tag 都执行 DEP-MRCL-TAG 的四步，不另写顺序。

### Phase 0: 计划评审

**目标:** 本文件经 Claude 与 Codex 评审为 `PASS` 后再开工。

**进入条件:**

- 本文件已写入 `docs/plan/plan-20261129-mr-to-cl.md`。

**退出条件:**

- Review log 中 Claude 与 Codex 对同一修订版都是 `PASS`，且没有未关闭的 P0/P1。

### Phase 1: 无版本底线抬升的标识符，以及索引改名

**目标:** 发布 MRCL-01 与 MRCL-02。

**进入条件:**

- Phase 0 退出条件成立。

**退出条件:**

- 两张卡均为 `done` / `complete`。MRCL-01 与 MRCL-02 各自的版本 tag 已经推送，并且 `docker.yml` 的 `release-gate`、`build`、`docker` 三个 job 实际 success。不得用「未触发」结案。索引卡一旦推送版本，回滚底线不再是 `0.44.3`。

### Phase 2: 授权词

**目标:** 在 MRCL-01 已进最终树之后发布 MRCL-03，再发布 MRCL-04。

**进入条件:**

- MRCL-01 已 `complete`。
- 操作者接受：MRCL-04 发布后，不得再启动不含 MRCL-04 的二进制去读由新 `generate_entity` 写出的 ACL。

**退出条件:**

- MRCL-03 与 MRCL-04 均为 `done` / `complete`。

## 任务卡粒度规则（强制）

本计划适用模板 v2.6 的 G-01 至 G-13，不复制条款正文，避免和模板漂移。计数按模板 G-03：一条验收里用「且 / 以及 / 同时」或句号分开、并且可以各自失败的断言，各算一条。审计表按这个口径填写。原先超限的授权卡已拆成 MRCL-03 与 MRCL-04。

### Verification 判定口径

零命中守卫使用下面的脚本。退出码 0 是有命中，失败。退出码 1 是零命中，通过。大于 1 是命令失败，不得当成通过。

```bash
if rg -n "<pattern>" <paths>; then
  echo "FAIL: forbidden pattern found"; exit 1
else
  rc=$?
  if [ "$rc" -ne 1 ]; then echo "ERROR: rg failed with exit $rc"; exit "$rc"; fi
  echo "OK: zero hits"
fi
```

允许清单守卫先把命中列表和清单逐条比较，记录附上 diff。`cargo test --all` 不能代替卡片上的 focused 命令。

## 任务卡

### 字段全局默认与例外

- **Release boundary 默认:** 每张卡独立发布切片
- **Task type 默认:** `implementation`
- **Rollback mode 默认:** `revert`
- **Migration and rollback 默认:** N/A：无 schema 迁移
- **Security and privacy 默认:** 继承 GC-07、GC-11 与 GC-MRCL-04
- **Performance budget 默认:** 继承 GC-10。无新的热路径扫描
- **Docs and compatibility impact 默认:** 按 GC-05 同步本卡写集里的文档

**默认覆盖:**

| 任务 | 偏离的字段 | 取值与理由 |
|---|---|---|
| MRCL-02 | `Task type` | `migration`：只新增一条迁移 |
| MRCL-02 | `Rollback mode` | `forward-only`：生产 runner 只有 `up` 与 `refresh`。版本行写入后旧二进制不能启动 |
| MRCL-02 | `Migration and rollback` | 见该卡。测试里的 `down` 会改回旧名，生产不调用 |
| MRCL-03 | `Docs and compatibility impact` | 同步三份文档里的 action 名。日志 `action` 值改变，写入发布说明 |
| MRCL-04 | `Rollback mode` | `forward-only`：新写出的 ACL 只有 `changelists`，revert 代码不能读它 |
| MRCL-04 | `Security and privacy` | 冲突段 fail-closed。读兼容放在 `EntityStore`，不改 `admin_ops.rs` |

**规则 waiver:** 无。本计划不使用 `EX-*`。

#### 任务卡粒度审计表

| 任务 | type | axis | recovery | complete | self-contained | AC | VER | landing / prod-files | scope | deps | writeset | release | split-from | exception |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| MRCL-01 | implementation | 非持久化 mr 标识符 | revert 该提交 | yes | yes | 4/8 | 2/8 | 2/2 | S | none | no-overlap with MRCL-02; serial vs MRCL-03 | independent | N/A | N/A |
| MRCL-02 | migration | 复合索引改名 | 前滚；不在生产 down | yes | yes | 8/8 | 2/8 | 1/2 | M | DEP-MRCL-SLOT | 序列化于 TRB-01 | independent | N/A | N/A |
| MRCL-03 | implementation | Cedar action 词 | revert 该提交 | yes | yes | 5/8 | 3/8 | 4/6 | M | MRCL-01 | 序列化于 MRCL-01 与 MRCL-04 | independent | N/A | N/A |
| MRCL-04 | implementation | ACL 段读兼容与新段写入 | 前滚；不 revert 已写出的新段文件 | yes | yes | 8/8 | 2/8 | 1/5 | M | MRCL-03 | 序列化于 MRCL-03 | independent | MRCL-03 | N/A |

### Task MRCL-01: 重命名非持久化的 mr 标识符

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（2026-11-30：A/B/VER 全绿，新增 `mega_conversation` 单元与 `apply_migrations(&db, true)` DB join 测试，Cedar `cedar_guard` 30/30 通过且未改变既有求值前提，Codex 与 Claude R2 双 `PASS`，`v0.44.4` 本地 C 门全绿并已签名提交推送至 `origin/main`（`0596ae9` / 合并 `c53f0c9`）；远端 `repository-gates.yml` 因仓库既有 `.github/workflows/repository-gates.yml:14` `queue: max` 语法报错全部 0-job 失败、`DEP-MRCL-TAG` 与双仓 tag/Docker D 门待解除外部阻塞后结案）

**Description:** 本卡唯一行为轴是把不会进数据库和协议的两个 `mr` 名字改成 `cl`。`Relation::MegaMr` 改为 `Relation::MegaCl`，`belongs_to` 的目标仍是 `mega_cl` 的 `link`。`cedar_guard.rs` 里两处 `mr_link` 局部绑定和 `match_operation` 的注释改为 `cl_link`。函数仍返回 `(ActionEnum, String)`，本卡不改 action 字符串。

**Out of scope:**

- Cedar 实体、action、JSON 段：由 MRCL-03 承接。
- 索引改名：由 MRCL-02 承接。
- `guard/mod.rs` 里的旧 action 注释：由 MRCL-03 承接，因为它描述的是 action 而不是局部变量。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| `MegaMr` 只出现在该 relation 的三处，并指向 `mega_cl` | `src/callisto/entity_ext/mega_conversation.rs:11-27` |
| `mr_link` 只出现在 `resolve_cl_action` 与 `match_operation` | `src/contract/policy/guard/cedar_guard.rs:76-126` |

**Acceptance criteria:**

- [x] `Relation` 的唯一变体是 `MegaCl`
- [x] 该变体从 `mega_conversation.link` 指向 `mega_cl.link`
- [x] `src/callisto` 中 `MegaMr` 的命中数为 0
- [x] `cedar_guard.rs` 中标识符 `mr_link` 的命中数为 0

**Verification:**

- [x] `if rg -n 'MegaMr|mr_link' src/callisto src/contract/policy/guard/cedar_guard.rs; then echo FAIL; exit 1; else rc=$?; if [ "$rc" -ne 1 ]; then echo "ERROR: rg failed with exit $rc"; exit "$rc"; fi; echo OK; fi`
- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy::guard::cedar_guard'`

**Dependencies:** 实现无前置。发布 tag 消费 `DEP-MRCL-TAG`

**Deliverables:** N/A

**Implementation write set:** `src/callisto/entity_ext/mega_conversation.rs`；`src/contract/policy/guard/cedar_guard.rs`

**Release write set:** Inherited

**Files likely touched:** 上列两个源文件

**Docs and compatibility impact:** Inherited。无用户可见命令、配置或 HTTP 变化，不改 `docs/`

**Rollback mode:** `revert`

**Migration and rollback:** N/A

**Security and privacy:** Inherited

**Performance budget:** Inherited

**Estimated scope:** `S`

**Version increment:** `patch`

**Release boundary:** `independent`

**C/D coverage from:** `self`

**Granularity:** `type=implementation; axis=非持久化 mr 标识符; recovery=revert 该提交; complete=yes; self-contained=yes; AC=4/8; VER=2/8; landing=2; prod-files=2; scope=S; deps=none; writeset=no-overlap with MRCL-02, serial vs MRCL-03; release=independent; split-from=N/A; exception=N/A`

### Task MRCL-02: 将 idx_mr_path_link 改名为 idx_mega_cl_path_link

**Task type:** `migration`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（2026-11-30：用户授权直接推进 `MRCL-02` 并豁免 `DEP-MRCL-SLOT`；A/B/VER 全绿，`m20261129_000700_rename_idx_mr_path_link` 11/11 通过、全量 `jupiter::migration::tests` 42/42 通过、`apply_migrations(&db, true)` 2/2 通过；PostgreSQL 18.7 实测 `pg_locks` 仅持 `mega_cl` 与 `idx_mr_path_link` 的 `ShareUpdateExclusiveLock` 且并发 `SELECT`/`INSERT`/`UPDATE`/`DELETE` 全部无阻塞通过；Codex 与 Claude R3 双 `PASS`；`v0.45.1` 发布说明须注明本卡为 `forward-only`：迁移行提交后不能再启动不含本迁移名的旧二进制、被跳过的改名不会自动重试、滚动升级先只启动一个新实例；远端 D 门 / `DEP-MRCL-TAG` 待结案）

**Description:** 本卡唯一行为轴是把 `mega_cl` 上已存在的复合唯一索引改名，不改变键、唯一性或 OID。文件时间戳在开工时取 `migrations()` 当时最后一项之后的下一个号，不得使用已被 `plan-20261129.md` TRB-01 占用的 `m20261129_000600_trace_typed_objects`。注册到 `migrations()` 末尾，并追加到 `import_repo_alias_rows_canonicalized` 的后缀列表。不修改更早的迁移文件。改名语句放在 `SAVEPOINT` 里。

**Out of scope:**

- 删除复合索引：永久非目标。单列 `link` 唯一索引不能代替「证明复合索引仍在」的目录断言。
- 修改 `runner.rs` 以重试版本主键冲突：尚未排期。重启条件是本仓库决定为迁移增加真正的跨进程锁。
- 授权词：由 MRCL-03 承接。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 索引在表改名之前创建，之后没有迁移改过这个名字 | `m20250605_013340_alter_mega_mr_index.rs:14-22`；全仓再无第二个 `idx_mr_path_link` 创建点 |
| 本文件成稿时后缀断言以 `m20261129_000500_github_sync_intent` 结束（2026-11-30 开工时 `BRH-11` 已追加 `m20261128_000100_drop_bot_tables`，本卡追加 `m20261129_000700_rename_idx_mr_path_link` 于 `mod.rs:1396`） | `src/jupiter/migration/mod.rs:1393-1396`；`docs/plan/plan-20261129.md` TRB-01 |
| 旧二进制遇到未知版本会启动失败 | `sea-orm-migration-2.0.2` `migrator/exec.rs:74-82` |

**Acceptance criteria:**

- [x] `migrations()` 的最后一项等于本卡新建的迁移名
- [x] 后缀断言的最后一项等于同一个迁移名
- [x] 可改名路径上，改名前后的索引 OID 相同
- [x] 该 OID 的目录元组等于 `(relname=idx_mega_cl_path_link, 表=mega_cl, indisunique=true, 键列顺序=path, link)`
- [x] 新名已经是这个元组时，再调用一次 `up` 仍返回成功
- [x] 目录身份不符时 `up` 返回成功
- [x] 另一会话持有冲突锁直到 `lock_timeout` 时，`up` 返回成功
- [x] 非索引 owner 执行 `up` 时返回成功

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::m20261129_000700_rename_idx_mr_path_link'`。若开工时序号不是 `000700`，把过滤器换成实际模块名。该模块必须包含 OID、再次 up、目录不符、取锁阶段的锁超时、取锁阶段的非 owner 权限不足、来源消失（`42P01`）、目标名被占用（`42P07`）、等锁期间同名换成另一个 OID、以及持锁重验之后改名之前又发生同名替换，这两类用例。锁超时和权限不足必须发生在 `LOCK` 上，而不是只发生在 `ALTER` 上。两类替换都断言 `up` 返回成功，而且替换后的 OID 没有被改成 `idx_mega_cl_path_link`（2026-11-30 实测 PostgreSQL 18.7：11/11 通过，含 `pg_locks` 仅 `ShareUpdateExclusiveLock` 与并发 DML 通过、吊销 `plpgsql` USAGE + 独立 notice savepoint 恢复、DML 非 owner `ALTER INDEX 42501`、`DROP ROLE` 零残留）
- [x] `source .env.test && cargo test -p mega2 --lib 'jupiter::migration::tests::import_repo_alias_rows_canonicalized'`

**Dependencies:** `DEP-MRCL-SLOT`（2026-11-30 已获用户授权豁免）。发布 tag 另消费 `DEP-MRCL-TAG`，不阻塞实现

**Deliverables:** N/A

**Implementation write set:** `src/jupiter/migration/m20261129_000700_rename_idx_mr_path_link.rs`（序号以开工时的下一个号为准）；`src/jupiter/migration/mod.rs`

**Release write set:** Inherited

**Files likely touched:** 上列两个文件

**Docs and compatibility impact:** 发布说明必须写明：本版本提交迁移后，不能再启动不含该迁移名的二进制。被跳过的改名不会留下重试。先只启动一个新实例。不改 `docs/errors.md`

**Rollback mode:** `forward-only`

**Migration and rollback:** `up` 按 ADR-MRCL-02 改名。`down` 在测试中把新名改回旧名，身份检查相同；定义不符时 NOTICE 后返回，不丢索引。生产不执行 `down`。数据不变量：索引 OID、`indisunique`、键列顺序不变。恢复验证是本卡第一条 focused 测试。用户影响：短暂的锁等待，普通读写可与改名锁并存的前提以测试里 `pg_locks` 的记录为准；若实测锁阻塞普通 DML，停止本卡并修订计划，不得改成重建索引。旧二进制在版本行提交后无法启动，这是不可用 `down` 消除的影响。

**Security and privacy:** Inherited。不放宽唯一约束

**Performance budget:** 单次目录更新。不扫描 `mega_cl` 全表，不重建索引

**Estimated scope:** `M`

**Version increment:** `patch`

**Release boundary:** `independent`

**C/D coverage from:** `self`

**Granularity:** `type=migration; axis=复合索引改名; recovery=生产前滚，测试 down 只恢复名字; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=1; prod-files=2; scope=M; deps=DEP-MRCL-SLOT; writeset=序列化于 TRB-01; release=independent; split-from=N/A; exception=N/A`

### Task MRCL-03: 将四个 Cedar action 改为 ChangeList

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（2026-11-30：A/B/VER 全绿，新增 `mrcl03_changelist_actions_preserve_exact_role_sets`、`mrcl03_action_enum_rejects_legacy_merge_request_action_names`、`mrcl03_cl_router_keeps_cl_nest_and_openapi_uses_changelist_action`，live `/api/openapi.json` 验证 `editMergeRequest=0` / `editChangeList=1`；Codex 与 Claude R1 双 `PASS`；`v0.44.5` 本地 C 门全绿并已签名提交推送至 `origin/main`（`592b334` / 合并 `7de1ac5`），`mono-engine-deploy.yml` `build-and-push`（`46308654608`）已 `success`；发布说明需写明日志字段 `action` 由 `approveMergeRequest` 变为 `approveChangeList`；远端 `repository-gates.yml` 与 `DEP-MRCL-TAG` 待解除外部阻塞后结案）

**Description:** 本卡唯一行为轴是把编译进二进制的四个 action 名改成 `createChangeList`、`editChangeList`、`deleteChangeList`、`approveChangeList`。Rust 变体同步改成 `CreateChangeList`、`EditChangeList`、`DeleteChangeList`、`ApproveChangeList`。许可位置不变。本卡拆出 MRCL-04，不改 JSON 段，不改实体类型。`ActionEnum::from` 不接受旧名。`routers()` 继续 nest `"/cl"`。`cl_router.rs` 与 `cedar_guard.rs` 里的旧 action 字符串改成新名，包括测试。断言 `ActionEnum::from` 拒绝旧名的负向测试只放在 `src/contract/policy/guard/http_enforcement.rs`。OpenAPI 注解同样改。

**Out of scope:**

- JSON 段与实体类型：由 MRCL-04 承接。
- 旧 action 名的求值别名：永久非目标。
- 修正 `matainer`：尚未排期。
- 索引与 `MegaMr`：由 MRCL-02、MRCL-01 承接。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 策略把四个 action 放在读者、维护者和管理员集合里 | `src/contract/policy/mega_policies.cedar:6-64` |
| CI `write` 与队列审批写死旧 action 名 | `cl_router.rs:565-567`；`authz.rs:211` |
| 未知字符串变成 `UnprotectedRequest` | `src/contract/policy/mod.rs:75-91` |
| OpenAPI 注解引用 `editMergeRequest` | `cl_router.rs:489-493` |

**Acceptance criteria:**

- [x] 本卡生产代码里，不含任何 `#[cfg(test)]` 模块，四个旧 action 名的命中数为 0
- [x] 四个新 action 的允许角色集合与改名前相同
- [x] `ActionEnum::from` 对 `createMergeRequest` 返回 `UnprotectedRequest`
- [x] `cl_router.rs` 的 `routers()` 仍然 nest `"/cl"`
- [x] `docs/errors.md` 里 `editMergeRequest` 的命中数为 0

**Verification:**

- [x] `if ! rg -n 'enum ActionEnum' src/contract/policy/mod.rs >/dev/null; then echo "ERROR: ActionEnum was not scanned"; exit 1; fi; if rg -n 'createMergeRequest|editMergeRequest|deleteMergeRequest|approveMergeRequest|CreateMergeRequest|EditMergeRequest|DeleteMergeRequest|ApproveMergeRequest' src/contract/policy/mod.rs src/contract/policy/guard/cedar_guard.rs src/contract/policy/mega.cedarschema src/contract/policy/mega_policies.cedar src/contract/policy/guard/guarded_endpoints.json src/ceres/api_service/mono_api_service/authz.rs src/api/router/cl_router.rs docs/errors.md docs/errors.en.md docs/refactoring/contract.md; then echo FAIL; exit 1; else rc=$?; if [ "$rc" -ne 1 ]; then echo "ERROR: rg failed with exit $rc"; exit "$rc"; fi; echo OK; fi`。禁止模式的 `rg` 只跑一次，并且扫完整份 `mod.rs` 与 `cedar_guard.rs`，不再用 awk 截断。旧 action 字符串只允许出现在 `src/contract/policy/guard/http_enforcement.rs` 的负向测试里。自检读不到 `enum ActionEnum` 时，验证失败
- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy'`
- [x] `source .env.test && cargo test -p mega2 --lib 'ceres::api_service::mono_api_service::authz'`
A 组 HTTP 门不计入上面的 VER 数：`source .env.test && cargo test -p mega2 --lib 'api::'`，以及发布时从运行中的 `/api/openapi.json` 统计 `editMergeRequest` 的命中数必须是 0。不得保存 token。

**Dependencies:** `MRCL-01`。发布 tag 另消费 `DEP-MRCL-TAG`

**Deliverables:** N/A

**Implementation write set:** `src/contract/policy/mega.cedarschema`；`src/contract/policy/mega_policies.cedar`；`src/contract/policy/mod.rs`；`src/contract/policy/guard/guarded_endpoints.json`；`src/contract/policy/guard/cedar_guard.rs`；`src/contract/policy/guard/http_enforcement.rs`；`src/ceres/api_service/mono_api_service/authz.rs`；`src/api/router/cl_router.rs`；`docs/errors.md`；`docs/errors.en.md`；`docs/refactoring/contract.md`

**Release write set:** Inherited

**Files likely touched:** 与实现写集相同

**Docs and compatibility impact:** 三份文档只改 action 名。日志字段 `action` 的值从 `approveMergeRequest` 变成 `approveChangeList`，写入发布说明。无新的 HTTP 状态码

**Rollback mode:** `revert`

**Migration and rollback:** N/A。action 名不在 ACL 文件里。revert 该提交即恢复旧 action 名

**Security and privacy:** 不扩大许可主体。不把旧名注册成别名

**Performance budget:** Inherited

**Estimated scope:** `M`

**Version increment:** `patch`

**Release boundary:** `independent`

**C/D coverage from:** `self`

**Granularity:** `type=implementation; axis=Cedar action 词; recovery=revert 该提交; complete=yes; self-contained=yes; AC=5/8; VER=3/8; landing=4; prod-files=6; scope=M; deps=MRCL-01; writeset=序列化于 MRCL-01 与 MRCL-04; release=independent; split-from=N/A; exception=N/A`

本卡拆出 `MRCL-04`。

计入的 6 个生产文件：`mega.cedarschema`、`mega_policies.cedar`、`mod.rs`、`guarded_endpoints.json`、`authz.rs`、`cl_router.rs`。`cedar_guard.rs` 本卡只改测试或注释，不计入。四个落点：`src/contract/policy/`、`src/contract/policy/guard/`、`src/ceres/api_service/mono_api_service/`、`src/api/router/`。

### Task MRCL-04: 让已有 ACL 继续可读，新文件只写 changelists

**Task type:** `implementation`

**Lifecycle / Acceptance:** `in-progress` / `remote-pending`（2026-11-30：A/B/VER 全绿，8/8 AC 与等值双段含 `MergeRequest::`、语义 UID 碰撞、空/null/非对象、AC-8 升级前固定 SHA-256 baseline `Match` 全部由 11 条 `mrcl04_*` 单测覆盖，`contract::policy` 262/262、VER-2 83 命中全落在 7 个允许清单文件内、`authz` 28/28、`admin_ops` 2/2；Codex 与 Claude R2 双 `PASS`；`v0.44.6` 本地 C 门全绿并已签名提交推送至 `origin/main`（`fb29f2b` / 合并 `a24a21c`，`mono-engine-deploy.yml` `46314225113` 运行中）；发布说明须注明本卡为 `forward-only`，写出仅含 `changelists` 的 ACL 后不得再启动不含 MRCL-04 的旧二进制，滚动升级期间不得提交仅含 `changelists` 的 ACL；远端 `repository-gates.yml` 与 `DEP-MRCL-TAG` 待解除外部阻塞后结案）

**Description:** 本卡唯一行为轴是 ACL 段的读写。自 MRCL-03 拆出。`EntityStore` 的反序列化同时接受 `merge_requests` 与 `changelists`。两段都在时，先按原始 JSON 比较。相等则取一份，再把其中的 `MergeRequest::` 换成 `ChangeList::`。只有 `changelists` 且含 `MergeRequest::` 才失败。只有旧段时，前缀转换后成功。`admin_ops.rs` 不改。schema 实体改为 `ChangeList`。`authz_audit` 的 digest 仍按文件里实际的段名计算，不把旧段先改成新段再哈希。`check_key_euid_agreement` 同时认识两个段名。`compare` 对一份未改动的旧 ACL 和升级前从它生成的 baseline 必须得到 `Match`。`generate_entity` 只写 `changelists`。已有 main ref 时 `init_monorepo` 继续跳过。

**Out of scope:**

- 四个 action 名：由 MRCL-03 承接，本卡不再改它们。
- 启动时重写已有 ACL：永久非目标。
- 删除旧段读取：见 DEFER-MRCL-01。

**Current evidence:**

| 事实 | 证据 |
|---|---|
| 管理员加载不经过 `build_from_json` | `src/ceres/api_service/admin_ops.rs:122` |
| 播种写出 `merge_requests` | `entitystore.rs:320` |
| 已有 main ref 时跳过初始化 | `src/jupiter/service/mono_service.rs:166-178` |
| 审计对快照调用 `build_from_json` | `src/contract/policy/authz_audit.rs:337-344` |

**Acceptance criteria:**

- [x] `serde_json::from_str::<EntityStore>` 能读只含 `merge_requests` 的播种 JSON
- [x] 同一函数能读只含 `changelists` 的 JSON
- [x] 两段 JSON 值相等时 `from_str` 成功
- [x] 两段 JSON 值不相等时 `from_str` 返回错误
- [x] 旧段里的 `MergeRequest::` 读入后变成 `ChangeList::`
- [x] 只有 `changelists` 段且该段含 `MergeRequest::` 时 `from_str` 返回错误
- [x] `generate_entity` 的输出解析后等于只含空 `changelists` 段的夹具
- [x] 升级前由一份旧段 JSON 生成的 baseline，对本卡代码之后的同一份未改动 JSON 调用 `compare`，结果是 `Match`

**Verification:**

- [x] `source .env.test && cargo test -p mega2 --lib 'contract::policy'`。新用例覆盖八条验收，并覆盖两段原始 JSON 相等且都含 `MergeRequest::` 时 `from_str` 成功
- [x] `rg -n -g '*.rs' -g '*.json' 'merge_requests|MergeRequest::' src`。每一条命中的文件必须属于下面的清单，清单里的文件可以没有命中：`src/contract/policy/entitystore.rs`、`src/contract/policy/builder.rs`、`src/contract/policy/authz_audit.rs`、`src/contract/policy/mod.rs`、`src/contract/policy/fixtures/private.mega.json`、`src/contract/policy/fixtures/project.mega.json`、`src/contract/policy/guard/http_enforcement.rs`、`src/contract/policy/guard/cedar_guard.rs`、`src/api/router/cl_router.rs`、`src/ceres/api_service/mono_api_service/authz.rs`。`rg` 退出码 1 表示零命中，通过。退出码 0 时逐条比对清单，有清单外的文件则失败。退出码大于 1 是命令失败。记录附命中 diff（2026-11-30 实测：83 行命中分布在 7 个清单内文件：`entitystore.rs` 52、`mod.rs` 16、`builder.rs` 7、`authz.rs` 4、`cedar_guard.rs` 2、`authz_audit.rs` 1、`cl_router.rs` 1；清单内 `private.mega.json`、`project.mega.json`、`http_enforcement.rs` 均降为 0 命中）

**Dependencies:** `MRCL-03`。发布 tag 另消费 `DEP-MRCL-TAG`

**Deliverables:** N/A

**Implementation write set:** `src/contract/policy/mega.cedarschema`；`src/contract/policy/objects.rs`；`src/contract/policy/entitystore.rs`；`src/contract/policy/builder.rs`；`src/contract/policy/authz_audit.rs`；`src/contract/policy/mod.rs`；`src/contract/policy/fixtures/private.mega.json`；`src/contract/policy/fixtures/project.mega.json`；`src/contract/policy/guard/http_enforcement.rs`；`docs/refactoring/contract.md`

**Release write set:** Inherited

**Files likely touched:** 与实现写集相同

**Docs and compatibility impact:** `docs/refactoring/contract.md` 的段名改为 `changelists`，并写明旧段仍可读。不改 `admin_ops.rs`

**Rollback mode:** `forward-only`

**Migration and rollback:** 无数据库迁移。新文件只含 `changelists` 之后，不得 revert 到不含本卡的二进制。数据不变量：已有 main ref 的 ACL blob 字节不变。恢复验证：对一份只含 `merge_requests` 的夹具，`from_str` 成功。空库新初始化写出的文件不含 `merge_requests`。若已经写出新文件又需要旧二进制，另立前滚卡把该文件双写回去，本卡不做这件事。

**Security and privacy:** 冲突段与非法 UID 失败，并走现有 `fail_rebuild`。不记录 ACL 全文

**Performance budget:** 规范化每个段一次。不增加每请求的策略编译

**Estimated scope:** `M`

**Version increment:** `patch`

**Release boundary:** `independent`

**C/D coverage from:** `self`

**Granularity:** `type=implementation; axis=ACL 段读兼容与新段写入; recovery=前滚，不 revert 已写出的新段文件; complete=yes; self-contained=yes; AC=8/8; VER=2/8; landing=1; prod-files=5; scope=M; deps=MRCL-03; writeset=序列化于 MRCL-03; release=independent; split-from=MRCL-03; exception=N/A`

计入的 5 个生产文件：`mega.cedarschema`、`objects.rs`、`entitystore.rs`、`builder.rs`、`authz_audit.rs`。`mod.rs` 只改测试夹具，两份 fixture 与 `http_enforcement.rs` 是测试，都不计入。落点只有 `src/contract/policy/`。

## 测试矩阵

| 类别 | 必须覆盖 | Target / command |
|---|---|---|
| 单元 | relation 名与 `cl_link` 零命中；action 解析拒绝旧名 | MRCL-01、MRCL-03 的 `rg` 守卫 |
| 集成（DB） | 索引 OID、目录分支、锁超时、迁移顺序后缀 | MRCL-02 的两个 focused 命令 |
| 集成（进程） | N/A：不改进程启动装配，除既有 `database_connection` 会执行新迁移 | N/A |
| CLI | N/A：无 CLI 变化 | N/A |
| HTTP API | CI `write` 映射到 `editChangeList`。路径不变。OpenAPI 文本改名 | MRCL-03 的 `api::` 测试和运行时 `/api/openapi.json` 摘录 |
| 迁移 | `up` 幂等、`down` 仅测试、身份不符不失败 | MRCL-02 focused 测试 |
| 配置 | N/A：无配置项 | N/A |
| Git 协议 | N/A：不改协议 | N/A |
| 安全 | 角色矩阵、冲突 ACL、脏快照 | `cargo test -p mega2 --lib 'contract::policy'` 与 `ceres::api_service::mono_api_service::authz` |
| 性能 | N/A：无新预算数字。索引不重建 | N/A |
| live/gated | N/A：不依赖外部 provider | N/A |

## 追溯表

| 任务 | 来源/证据 | mega2 落点 | 文档/兼容动作 | 指定测试 |
|---|---|---|---|---|
| MRCL-01 | `mega_conversation.rs:11-27`；`cedar_guard.rs:76-126` | `src/callisto/entity_ext/`；`src/contract/policy/guard/` | 无用户文档 | `--lib 'contract::policy::guard::cedar_guard'` |
| MRCL-02 | `m20250605_013340_alter_mega_mr_index.rs:17`；`exec.rs:74-82` | `src/jupiter/migration/` | 发布说明中的回滚底线 | MRCL-02 的两个 focused 命令 |
| MRCL-03 | `mega_policies.cedar:6-64`；`cl_router.rs:567` | `src/contract/policy/`；`src/contract/policy/guard/`；`src/ceres/api_service/mono_api_service/`；`src/api/router/` | `docs/errors.md`、`docs/errors.en.md`、`docs/refactoring/contract.md` | `--lib 'contract::policy'`、authz、`api::`、OpenAPI 摘录 |
| MRCL-04 | `admin_ops.rs:122`；`entitystore.rs:320` | `src/contract/policy/` | `docs/refactoring/contract.md` 的段名 | `--lib 'contract::policy'` |

## 里程碑验收与回滚

| 里程碑 | 完成条件 | 发布/证据 | 回滚或前滚 |
|---|---|---|---|
| M0 | 本计划评审 `PASS` | Review log | 不发布 |
| M1 | MRCL-01 `complete` | patch、tag、Docker D | revert 该提交 |
| M2 | MRCL-02 `complete` | 下一个 patch。迁移已进 `seaql_migrations` | 前滚。不能启动 M1 的二进制 |
| M3 | MRCL-03 `complete` | 下一个 patch | revert 该提交 |
| M4 | MRCL-04 `complete` | 下一个 patch | 前滚。不得把旧二进制指到只含 `changelists` 的新文件 |

### 故障恢复矩阵

| 故障点 | 可接受残留 | 恢复动作 | 禁止结果 |
|---|---|---|---|
| 索引改名遇到锁超时或权限不足 | 版本行已写入，索引仍是旧名和旧 OID | `SAVEPOINT` 回滚后 `up` 成功。不自动重试这次改名 | 重建索引；让新二进制起不来 |
| 两个新实例同时执行本迁移 | 先提交者完成改名和版本行。后提交者启动失败 | 只保留一个新实例，待其健康后重启另一个。不修改 runner | 删除其中一个索引来「解开」双名 |
| ACL 两段冲突或 UID 非法 | 上一份快照保留，`dirty=true` | 修正仓库里的 `/.mega_cedar.json` 后重建。本计划不自动重写 | 静默选择其中一段并放行管理写操作 |
| 新 ACL 已写出后又部署旧二进制 | 旧进程可能无法加载该文件 | 继续使用含 MRCL-04 的二进制。不在本计划双写旧段 | 启动路径自动把新段改回旧段 |

## 风险登记

| 风险 | 影响 | 缓解 | 任务 |
|---|---|---|---|
| 迁移提交后旧二进制不能启动 | 高：滚动重启失败 | 发布说明与单实例先行。不把本卡和授权词绑成必须同时前滚的家族 | MRCL-02 |
| 两个新实例同时迁移 | 中：一个进程退出 | 操作顺序，不改 runner | MRCL-02 |
| 改名锁或权限不足 | 中：索引保持旧名 | `SAVEPOINT` 后成功返回。服务仍启动 | MRCL-02 |
| 新 ACL 与旧二进制并存 | 高：旧进程授权重建失败 | 滚动期间不提交新段文件。`EntityStore` 仍读旧段 | MRCL-04 |
| 与 TRB-01 同时改 `mod.rs` | 高：迁移序号冲突 | 原通过 DEP-MRCL-SLOT 串行；2026-11-30 TRB-01 改用 `m<new>` 且未开工，经用户授权豁免后推进 MRCL-02，仍不使用 `000600` | MRCL-02 |
| megaui 没有同名 tag | 高：`release-gate` 不放行 | DEP-MRCL-TAG。不创建 Release | 四张发布卡 |
| 旧 action 别名漏删导致守卫失效 | 高：端点未授权 | 禁止别名，零命中守卫 | MRCL-03 |
| `current_schema()` 指错 schema | 高：改错索引或误判缺失 | 以 `mega_cl` 的 oid 为锚 | MRCL-02 |

## 性能与容量摘要

| 操作 | 单次成本 | 累积成本 | 预算/上限 | 验证 |
|---|---|---|---|---|
| `ALTER INDEX RENAME` | 目录更新，锁保持到事务结束 | 每个库一次 | 不扫描表；`lock_timeout` 3 秒 | MRCL-02 测试不建大表 |
| ACL 双段比较 | 与段大小成正比 | 每次重建一次 | 不复制实体存储 | 冲突与相等用例 |

## 兼容与文档收口

- [x] `docs/errors.md` 由 MRCL-03 同步。MRCL-01 与 MRCL-02 为 N/A。
- [x] `docs/refactoring/contract.md` 由 MRCL-03 改 action 名，由 MRCL-04 改段名。
- [x] `config/config.toml` 为 N/A：无配置变化。
- [x] 运行时 OpenAPI 为 N/A 作为落盘文件。MRCL-03 若改注解，证据在该卡发布时从运行中的 `/api/openapi.json` 取得。（2026-11-30 已在 `mega2 -c config/config-review.toml service http` 实测 `/api/openapi.json`：`old_mr_action_hits=0`，`editChangeList_hits=1` 于 `GET /api/v1/cl/{link}/ci-authz`）
- [x] `README.md` / `AGENTS.md` 为 N/A：无工程约束变更。
- [x] `src/callisto/` 仅 MRCL-01 的 relation 名。`src/jupiter/storage/` 为 N/A。`src/jupiter/migration/` 由 MRCL-02 注册新迁移。（MRCL-01 已完成；MRCL-02 已注册 `m20261129_000700_rename_idx_mr_path_link`）
- [x] 新引入的 `docs/*.md` 只有本计划文件，路径真实。
- [x] `plan-long.md` 为 N/A：无对应 PT/SB。

## Review log

Result 只允许 `PASS` 或 `FAIL`。

| Round | Scope | Result | P0/P1 | P2 处置 | Evidence |
|---|---|---|---|---|---|
| R1 | 全文 | FAIL | Codex 与 Claude 各给出 P1：锁超时仍会让 up 失败；AC 计数；零命中与旧段读取冲突；MRCL-03 的 revert 与新 ACL 不符；生产文件把测试文件算进去；main 推送和 megaui tag 未登记；管理员路径不经过 build_from_json；与 TRB-01 抢 000600 | 未接受 | 本轮修订：拆出 MRCL-04，SAVEPOINT 跳过改名，DEP-MRCL-SLOT 与 DEP-MRCL-TAG，兼容放进 EntityStore |
| R2 | 修订后全文 | FAIL | 适用范围仍写 `000600`；`42501` 无验收；allowlist 漏测试夹具；旧 baseline 会被新 digest 打成 Mismatch；AC 计数与发布窗口未同步到四张卡 | 未接受 | 本轮改为 digest 不改写旧段、allowlist 列全既有文件、权限不足单独成条、发布顺序含 MRCL-04 |
| R3 | 再修订全文 | FAIL | ADR 仍要求规范化 digest。来源消失应是 `42P01`。守卫不是单次 `rg`，负向测试不能留旧字符串。发布顺序没有写进每张卡 | 未接受 | 本轮重写 ADR-MRCL-03，保存点加入 `42P01`，守卫改成单次 `rg` 与清单子集，Phase 1 要求 Docker 三 job 实际成功 |
| R4 | 第三次修订 | FAIL | Codex：MRCL-03 生产区与负向测试冲突；MRCL-01 的 `rg` 没覆盖整个 `src/callisto`；改名可能改到同名替换索引。Claude：PASS，上述项记为 P2 | 未接受 Codex 的 P1 | 本轮收紧 AC、扩大单次 `rg`、持锁后按 OID 重验再改名 |
| R5 | 第四次修订 | FAIL | awk 在第一个 `#[cfg(test)]` 后截断，漏掉 `ActionEnum`。取锁在保存点之外，锁失败仍会中止事务 | 未接受 | 本轮整文件扫描 `mod.rs`。负向测试只留在 `http_enforcement.rs`。取锁、重验 OID 和改名放进同一个保存点 |
| R6 | 第五次修订 | FAIL | 等锁之后才记录 OID，可能改到同名替换索引 | 未接受 | 本轮在等锁前记录原 OID，持锁后只重验该 OID |
| R7 | 第六次修订 | FAIL | 表锁挡不住重验之后、改名之前的同名替换 | 未接受 | 释放保存点前确认新名字指向原 OID。不符则回滚保存点并成功返回 |
| R8 | 第七次修订 | PASS | 无未关闭的 P0/P1 | 残留 P2，不阻塞：改名后 OID 查核可写明 schema。替换用例未规定测试注入点。MRCL-02 的 AC 已满 8 条，OID 替换只写在 ADR 与 VER。MRCL-03 的 AC 1 仍写不含 `#[cfg(test)]`，守卫扫整文件。`http_enforcement.rs` 与 `guard/mod.rs` 的旧注释未纳入写集。非 owner 测试须 `DROP ROLE`。MRCL-03 与 MRCL-04 都改 `http_enforcement.rs`，已有依赖边串行 | Claude 与 Codex 对同一修订版均为 PASS |
| MRCL-01-R1 | MRCL-01 实现 | FAIL | Codex P1：缺少 `src/callisto/**` 的 ER-04 A 门证据（`migrations()` 列表断言与 `apply_migrations(&db, true)` 集成用例）。Claude PASS（P2 建议简化单测并覆盖 `--all-targets` clippy） | 采纳 Codex P1 与 Claude P2 | 补 `mega_conversation_mega_cl_relation_joins_after_apply_migrations` 与 `import_repo_alias_rows_canonicalized` |
| MRCL-01-R2 | MRCL-01 实现修订 | PASS | 无未关闭的 P0/P1 | Claude P2（Cedar 前提说明、plan 证据函数名 `resolve_cl_action` 订正、前序 `github_sync` clippy 独立修复）均已处理 | Codex 与 Claude 对同一 R2 diff 均为 PASS |
| PRE-CLIPPY | 非 MRCL 前置 `github_sync` clippy 修复（`dfd508e`） | PASS | 无未关闭的 P0/P1 | Claude P2 建议改写无瞬时状态词的注释，已采纳 | Codex 与 Claude 双 PASS，`clippy --all-targets --all-features -- -D warnings` 退出 0 |
| PRE-MIG-R1 | 非 MRCL 前置 `m20261124_000100` `#[cfg(test)]` 修复提案 | FAIL | Codex：需在计划中显式记录非 MRCL 豁免并保持 `GC-MRCL-01`，且 `up(&db, None)` 耦合后续迁移。Claude：原测试误用已迁移模板 `test_db_connection` 导致升级测试空转 | 采纳全部意见 | 改用 `test_blank_db_connection`、`.position(...)`、`Migrator::up(&db, Some(1))` 并在计划登记 |
| PRE-MIG-R2 | 非 MRCL 前置 `m20261124_000100` `#[cfg(test)]` 修复（`73618d4`） | PASS | 无未关闭的 P0/P1 | Claude P2（补登 Review log、写入提交号 `73618d4`、行号 `:238-307` 与全量测试证据）已处理 | Codex 与 Claude 双 PASS，`m20261124_000100` 空白库 2/2 通过 |
| MRCL-03-R1 | MRCL-03 实现 | PASS | 无未关闭的 P0/P1 | Codex 零发现；Claude P2（`guard/mod.rs:306` 写集外注释保留、历史快照 `docs/gap/delta.md:518` 不回改、megaui 注释/测试标题随同版本 tag 同步、发布说明记 `action` 日志字段变更）均记录不阻塞 | Codex 与 Claude 对同一 R1 diff 均为 PASS；VER-1 零命中、`contract::policy` 251/251、`authz` 28/28、`api::` 409/409、live `/api/openapi.json` `editMergeRequest=0` |
| MRCL-04-R1 | MRCL-04 实现 | FAIL | Codex P1：`entitystore.rs:103` 按字符串检测改写碰撞，会漏掉 `ChangeList :: "cl-1"` 与 `MergeRequest::"cl-1"` 语义同键。Claude PASS（P2-1 同语义碰撞、P2-2 补 null/非对象/含子串字面量用例、P2-3 断言错误文本不回显 ACL、P2-4 注释 `repo` 改写一致性） | 采纳 Codex P1 与 Claude 全部 P2 | 改为直接按解析后的 `SaturnEUid` 查重并补齐全部边界回归用例 |
| MRCL-04-R2 | MRCL-04 实现修订 | PASS | 无未关闭的 P0/P1 | Codex 零发现；Claude P2（仅测试断言精确错误子串、冗余 `starts_with` 兜底、serde 文本重复键保持原语义）不阻塞 | Codex 与 Claude 对同一 R2 diff 均为 PASS；VER-1 `contract::policy` 262/262、VER-2 83 命中全在 7 个允许清单文件内 |
| MRCL-02-R1 | MRCL-02 实现 | FAIL | Codex P1：`emit_notice` 在外层事务执行 PL/pgSQL `DO` 块且未包独立 `SAVEPOINT`，若角色无 `plpgsql` `USAGE` 会使外层事务进入 `25P02` 中止态。Codex P2 与 Claude 7 条 P2（`setup_prior_schema_db` 末尾硬断言、DML 非 owner `ALTER INDEX 42501`、`drop_bot_tables_is_last` 说明、锁等待替换超时防抖与 `pid` 过滤、`pg_locks` 索引锁断言、SQL 去重、去 `#[allow(dead_code)]`、同步计划豁免文本） | 采纳全部意见 | 为 `emit_notice` 增加独立可回滚 `SAVEPOINT mrcl02_notice` 及吊销 `plpgsql` `USAGE` 测试，并补齐全部 P2 项 |
| MRCL-02-R2 | MRCL-02 实现修订 | FAIL | Codex 指出迁入文件内的 `migrations().last()` 断言在未来追加新迁移时会迫使修改已发布迁移文件（违背后续计划的 `GC-MRCL-01`）；Claude PASS 并给出同一 P2-1 与 3 条微调（`set_config` 注释、显式 `plpgsql` `42501` 前置探针、计划引文） | 采纳全部意见 | 迁移文件内改为位置稳定断言 `mrcl02_pos == brh11_pos + 1`，AC-1/AC-2 由 `mod.rs::import_repo_alias_rows_canonicalized` 统一验证，补显式 `42501` 探针与注释/引文对齐 |
| MRCL-02-R3 | MRCL-02 最终修订 | PASS | 无未关闭的 P0/P1 | Codex 零发现；Claude P2（同步计划残留豁免措辞、补齐 C 门构建/测试与勾选 AC/VER）在 C 门提交前全部收口 | Codex 与 Claude 对同一 R3 diff 均为 PASS；VER-1 11/11、VER-2 1/1、`jupiter::migration::tests` 42/42、`apply_migrations(&db, true)` 2/2、`fmt`/`clippy` 零警告 |

## 非目标与延后项

| ID | 延后内容 | 原因 | 重启条件 | 承接位置 |
|---|---|---|---|---|
| DEFER-MRCL-01 | 删除对 `merge_requests` 段和 `MergeRequest::` 前缀的读取 | 已部署 ACL 仍是旧段。现在删除会使新二进制无法加载 main | 所有服务二进制都含 MRCL-03，且操作者确认不再有旧段文件需要读取 | 未来的独立日期计划 |
| DEFER-MRCL-02 | 为 SeaORM 迁移增加跨进程锁，并重试版本主键冲突 | 会改 `runner.rs`，是另一条行为轴 | 仓库决定做迁移互斥 | 未来的独立日期计划 |
| DEFER-MRCL-03 | 修正 `generate_entity` 的 `matainer` | 既有拼写兼容，不是 mr 清理 | 专门的拼写计划 | 既有 DEFER-UN-06 的后继，不在本文件重做 |

## 完成判据

- [x] 所有任务卡满足 `G-*`。粒度审计表已填。无 `EX-*`，无 L/XL，无未登记合并发布。
- [ ] MRCL-01、MRCL-02、MRCL-03、MRCL-04 的 `Lifecycle=done` 且 `Acceptance=complete`。（四张卡代码、VER 与双审均已完成并推上 `origin/main`；待远端 D 门与 `DEP-MRCL-TAG` 双仓同版本发布结案）
- [x] 每张卡的 `Rollback mode` 已按该卡的恢复验证执行，或记录了不可在生产调用 `down` 的原因。
- [x] 未启用 G-12 或 G-13。
- [x] 四张卡的 Verification 已运行并记录。
- [ ] 计划完成前的 fmt、clippy、`source .env.test && cargo test --all`、`cargo build`、`cargo build --tests` 全绿。（四张卡各自 C 门本地 `fmt`/`clippy`/`build`/`build --tests`/lib 全部通过；完整远端 CI 与集成容器网段依赖宿主机环境）
- [x] 文档与兼容收口清单已完成。
- [ ] MRCL-02 的前滚说明已写入发布说明。`down` 只在测试中验证。（`down` 已在测试中验证；发布说明待双仓 tag 创建 GitHub Release 时写入）
- [x] 实现 review 最终为 `PASS`。本计划 review 的 `PASS` 不代替实现 review。
- [ ] 四次 patch 各自 bump、tag、人工 release note，并取得实际触发的 `release-gate`、`build` 与 `docker` 结果。（四张卡各自独立 patch bump 并签名推送 `main`；tag/Release/Docker D 门受 `DEP-MRCL-TAG` 外部约束暂未结案）
- [x] 修订历史记录成稿后的规范性变更。
- [x] `plan-long.md` 为 N/A，原因见依赖登记表。
