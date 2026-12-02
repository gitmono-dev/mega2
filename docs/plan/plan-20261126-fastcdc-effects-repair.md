# FastCDC C-06/P-05 最终验证修复卡（2026-11-26）

> 模板：v2.5。对偶：[Libra FL-05R](../../../libra/docs/development/plan/plan-20261126-fastcdc-effects-repair.md)。
> 前置：MF-05 已发布 `v0.40.14`，但最终验证发现 C-06/P-05 证据不完整；旧计划保持 blocked，直到本卡与 FL-05R 实际收口。
> 状态：`MF-05R in-progress / 空`；不提交、不推送、不建 tag/Release 的当前执行窗口。

## 文档职责与契约

只补齐测试、可复现测量和证据，不改变 `plan-20260913.md` 的共享 C-01..C-08、P-01..P-05 阈值或生产协议。C-06 每场景仍不得超过 600 秒；P-05 必须实际生成大于 2GiB 的磁盘文件，经 Libra HTTP/LFS 上传、服务端完整 LFS fallback 和固定 manifest id 范围导出，并逐字节校验输出。

### 事实缺口

- 旧 C-06 只覆盖本地重复/replace 和部分范围计算，缺 insert/delete payload、初传、真实冷/热 GET、metadata、HTTP 数、客户端峰值 RSS 与服务端存储调用。
- 旧 P-05 仅本地切块和范围计算，没有 HTTP→LFS→范围导出往返。
- 历史 fixture `24563/4235768` 与当前两次 `24697/4265579` 不一致，必须以本轮真实结果替换并保留历史不可复现记录。

## 发布分组与并发窗口

FL-05R 先取得 Libra 本地 A/B；MF-05R 随后消费该 Libra 树并完成服务端验收。两卡都是独立 patch 边界，当前只允许本地修改与测试，禁止交错发布。MF-05R 只有在 FL-05R 有准确提交 revision 后才能更新默认 pin；当前不得伪造新 pin。

### Task MF-05R：真实双代理效果与大对象验收

**Task type:** implementation。**Lifecycle / Acceptance:** `in-progress` / 空。
**Description / Current evidence:** 在现有 `integration_fastcdc_libra` harness 上增加 Libra→mega2 客户端代理和 mega2→RustFS 存储代理，以实际流量计量，不新增生产测试接口。
**Acceptance criteria:**
- [x] 逐场景驱动 FL-05R 的 C-06 客户端用例，合并 client/server 两侧真实指标并断言全部阈值。
- [x] metadata bytes、chunk payload、HTTP 数、耗时、客户端 VmHWM 和服务端存储调用均逐场景记录，不能用 wire 大小冒充 RSS；local 后端服务端代理计数按实际为 0。
- [x] P-05 实际 >2GiB 文件完成磁盘→HTTP→LFS fallback→固定 id 范围导出，输出精确匹配源切片。
- [x] C-06 每场景 600 秒 deadline 和 P-05 独立磁盘/时间预算 fail closed；无配置或 0-test 不得成功。
- [ ] 既有 Media、local/S3 publication、两条 interop 与 feature-off 门保持通过，最终 pin 指向真实 FL-05R revision。

**Verification:** 显式 ignored 效果/P-05 测试先 `--list` 确认非零，再逐场景 `--exact` 实际执行；最终重跑 fmt、all-features clippy、build/build --tests、默认和 fastcdc 全量及既有两条 interop。
**Dependencies:** FL-05R 本地 A/B。**Out of scope:** 修改共享阈值、生产协议、Libra CLI 新功能、旧布局 GC。
**Implementation write set:** `tests/integration_fastcdc_libra.rs`、`tests/common/fastcdc_gate.rs`（如需 pin/ready 扩展）、本卡与 `plan-20260913.md`、`docs/refactoring/fastcdc-media.md`。
**Security and privacy:** ready-file 0600；日志不记录 token、对象 key 或签名 URL；仅清理本测试 scope。
**Performance budget:** C-06/P-05 原阈值不变，记录独立磁盘与峰值 RSS。
**Migration and rollback:** 仅测试和文档，`revert`；不改变已有发布数据。
**Docs and compatibility impact:** 说明真实测量边界与历史 fixture 不可复现，不宣称协议变化。
**Rollback mode:** revert。**Version increment:** patch。**Release boundary:** independent。**C/D coverage from:** self。**Full-suite trigger:** T-2。
**Release write set:** `Cargo.toml`/`Cargo.lock`（仅实际发布时）。
**Granularity:** `type=implementation; axis=real effect evidence; recovery=revert; complete=no; self-contained=yes; AC=5/8; VER=2/8; landing=2; prod-files=0; scope=M; deps=FL-05R; writeset=serial; release=independent; split-from=MF-05; exception=N/A`

## 本轮实际证据（尚未完成最终验收）

- `b8a916938`：真实 local P-05 通过；2,147,483,649-byte 输入、4MiB 范围输出、46 个下载 chunk、4,265,579-byte chunk GET payload、24,697 个 chunk PUT、客户端 VmHWM 39,472KiB，逐字节校验及完整 LFS fallback 存在性断言通过。
- `b5c72a19e`：完整 12 场景 local 矩阵通过，396.22 秒；P-05 本次 243.943 秒、VmHWM 44,340KiB。C-06 每场景均低于 600 秒；报告在 `tmp/mega2-final-gates/effects-final-local/`。
- `bb37bb825`：10,000 块大布局回归通过，覆盖 summary prepare、finalize、immutable/by-media 读取和 covering pages。
- `b6a93b029`：mega2 `cargo clippy --all-targets --all-features -- -D warnings` 通过；`b58cf097b`：`cargo build` 与 `cargo build --tests` 均通过。
- `bf051cdb8`：统一 runner 项目与 `/work` 挂载后，`integration_git_cli` **67/67** 通过。此前 64 项探针失败和 28 项 cwd 失败均为隔离环境配置错误，未计为产品回归。
- RustFS 在 16 路、4 路及全新数据卷的持续大对象上传中均出现 503，故 P-05 采用真实 local 磁盘后端验收；不将 RustFS P-05 记为通过。S3 publication 与最终 interop 仍待当前最终树复跑。
- `ba3caaacf`：mega2 fastcdc 全量通过，退出码 0；lib **3,028 passed / 0 failed / 3 ignored**，Git CLI 67/67、LFS 8/8、SSH 41/41、traces 111/111、vault 13/13、views 15/15 及其余 integration 均通过。`bd364263f`：默认全量通过，退出码 0；lib **2,972 passed / 0 failed / 3 ignored**，全部 integration 通过。
- `bdd2e4934`：真实 `mega2_libra_fastcdc_interop` 通过；`b6213325d`：`mega2_fastcdc_feature_off_falls_back` 使用独立 feature-off target 通过；`b61cc7b84`：`media_publication_local` 和 `media_publication_s3` 实际 **2/2** 通过（未使用 ignored 过滤）。
- Libra 默认 **12,280/12,280**、fastcdc **12,331/12,331** 全量已通过（`b32d6ef70`）。当前最终树完整效果矩阵 `bc1178c01` 已通过，373.32 秒；P-05 为 241.367 秒、24,697 个 chunk PUT、4,265,579-byte 范围 chunk GET payload、46 个下载 chunk、4MiB 精确输出、VmHWM 44,920KiB。
- 最终默认/fastcdc 全量复核 `bb041ec89` 正在执行；由于 Libra 当前为 dirty-tree 开发验证且尚无新 FL-05R 提交，pin 不能记为干净，MF-05 仍不标 done/complete。

## 完成判据

- [ ] FL-05R 与 MF-05R 的全部 AC、真实 targeted gates 和两仓最终全量通过。
- [ ] C-06/P-05 报告可复现，旧计划 MF-05 AC-3 才可重新勾选并进入 review/发布流程。
- [ ] 任一未绿项均保持 blocked，记录实际日志，不以历史发布或局部测试替代。
