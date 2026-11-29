# Storage-only 提交后出站事件

本文是 mega2 **storage-only** 形态下 `[storage_events]` 静态配置的事实源。产品边界与任务追溯见 [`../plan/plan-20260912.md`](../plan/plan-20260912.md)。

> **状态（WH-01/WH-09/WH-12/WH-10/WH-02/WH-13/WH-11/WH-03/WH-04/WH-05/WH-06/WH-07/WH-08/WH-14 均已发布；WH-15 已实现——本文所在提交即其 `v0.10.40` bump 提交，推送、tag 与 `docker` job 绿灯的证据以 plan-20260912 的 WH-15 卡为准）：** 配置表面 + HTTPS HMAC 运输 + DNS 地址钉住（WH-12）+ 事件投影与静态过滤（WH-10）+ 有界 emitter 运行时（WH-02）+ CLI/service 清理尾段（WH-13）+ 启动 secret 绑定均已落地；WH-14 补齐 `shutdown_grace_seconds` 范围门与 `oci_repositories` 规范名门，WH-15 补齐 `installation_id` 记录字段与 drop 记账；已装来源 hook：Git B3 push 的 `repo.push`（WH-03）、OCI manifest 发布的 `oci.manifest.published`（WH-04）、LFS basic 实际上传的 `lfs.object.uploaded`（WH-05，presigned 直传为登记缺口），WH-06 挂上 FastCDC media finalize 的 `lfs.media.finalized`，WH-07/WH-08 的 Agent Capture 事件已随旧 Capture 退场（MTR-57）删除；当前只保留 `repo.push` / `oci.manifest.published` / `lfs.object.uploaded` / `lfs.media.finalized` 四类。HMAC `secret_ref` 在 disabled 时不解析。

## 配置

`[storage_events]` serde 缺省：

| 字段 | 缺省 | 作用 |
|---|---|---|
| `enabled` | `false` | 出站开关；启用要求 storage-only |
| `installation_id` | 省略 | 启用时必填；1..64 ASCII `[A-Za-z0-9_-]`；部署侧生成并持久写入，重启不得变 |
| `max_in_flight` | `16` | 运行时在途上限，范围 1..=64 |
| `connect_timeout_seconds` | `2` | 连接超时，范围 1..=5 |
| `request_timeout_seconds` | `5` | 含 DNS 的整段请求超时，范围 1..=10 |
| `shutdown_grace_seconds` | `5` | 关停宽限，范围 0..=10（WH-14）；`0` 表示立即 abort 在途任务，上界保证 ADR-WH-03 的 drain 有界 |
| `targets` | `[]` | 静态接收者；enabled 且为空合法（无接收者） |

`[[storage_events.targets]]` 在该项存在时必填 `id`、`url`、`secret_ref`、非空 `events`（`OX-57` 起允许订阅 `github_sync.state_changed`，每 target 最多 7 项，拒绝未知字面量、重复项与第 8 项，既有活跃四类 `repo.push` / `oci.manifest.published` / `lfs.object.uploaded` / `lfs.media.finalized` 均保持有效，MTR-57 退场的 `agent_capture.*` 保持拒绝）。`id` 为 1..32 ASCII `[A-Za-z0-9_-]`，不得重复。过滤数组缺省为空（空集合表示该来源不订阅，不是通配）。`url` 必须是 HTTPS，禁止 userinfo / query / fragment。以上数值范围与结构校验在 disabled 形态同样执行，只跳过 vault 取值。

过滤项按来源各自的维度校验（WH-10 / WH-14）：`git_paths`、`lfs_paths` 必须是绝对 canonical 路径；`oci_repositories` 必须是 canonical 小写 distribution `remoteName`，与入站 `/v2` 用同一判定——`valid_repository_name` 的唯一实现在 `src/common/oci_name.rs`，由 OCI router 与 config 校验共用（GC-02），大小写敏感、不做折叠。router 永不会产生的名字也永不会匹配，这种过滤项是静默失效的订阅，故 fail-closed 拒绝而不是接受。`agent_tenants`/`agent_repo_paths` 已随旧 Capture 退场（MTR-57）删除，仍出现的配置会被 strict unknown-field 校验拒绝。每个集合上限 64 项、每项 1..=256 bytes。

## 运输（WH-09；自 WH-11 起注入应用）

`HttpsEventTransport` 对每个 target 单次 POST，不重试（含 429/5xx）。禁止跟随 redirect，禁用环境代理。签名头：

- `X-Mega2-Event-Id`
- `X-Mega2-Timestamp`（UTC Unix 秒）
- `X-Mega2-Signature: sha256=<hex>`

HMAC-SHA256 输入为 `timestamp` 十进制秒、`.`、实际发送 body bytes。密钥必须是已解析 `SecretString` 的 `hex:<even-hex>`，解码后 32..=256 bytes。生产客户端没有 HTTP/私网逃逸开关。日志只记 target id / event type / 结果类别，不含 URL、secret、请求响应体或 reqwest 原文。

## 有界运行时（WH-02）

`StorageEventEmitter` 由 `Storage` 持有，默认为 disabled。`try_emit` 在 spawn 前 `try_acquire`，在途不超过 `max_in_flight`；已关闭的 admission 一律返回 `dropped_closed`。

**记录字段与 drop 记账（WH-15）：** emitter 持有 `[storage_events].installation_id`（`Option<Arc<str>>`；`Storage::new_with_connection` 装入的三个 disabled emitter 经 `from_config_disabled(&config)` 同样保留该值，`bind_storage_event_emitter` 只在 enabled 时替换它，因此 disabled 形态的 drop 行也带真实的安装身份），并把它作为 `installation_id` 字段写进**每一条 emitter 拥有的**日志行——带 `category=` 的投递行（含 lifecycle 的 `cancelled`/`panicked`）与 `storage_events dropped` 行；未配置时记 `-`。**边界：** 运输层（`storage_event_transport.rs`）用同一消息 `storage_events delivery` 另记一条只含 `target_id` / `event_type` / `outcome` 的行，以及 `storage_events_shutdown_complete` / `storage_events_startup_failure_drained` 两条生命周期回执，都**不**带该字段（transport 的 `post(target, body)` 契约不知道安装身份），按 `target_id` + `event_type` 与 emitter 行关联即可。该字段只是进程侧记录字段，**永不进入 wire envelope**（`metadata_projection_budget` 的六类 golden JSON 不变）。`try_emit` 的每个非 accepted 分支都 bump 对应的进程内 `AtomicU64` 计数（按 disposition 命名的七个：快照字段 `disabled` / `invalid_scope` / `invalid_event` / `size` / `filter` / `capacity` / `closed`，对应日志 `disposition=dropped_*`）并在**释放 admission gate 之后**输出一条 `storage_events dropped` 行——gate 临界区内不打日志、不做无界工作——对每个选中的 target 只克隆编译后的 target 与 body、spawn 发送任务并做原子计数与 channel 发送（ADR-WH-03）。其中 `dropped_disabled` 以 **debug** 级输出：默认关闭形态下 OCI / LFS / media / agent 四类 adapter 的每次提交都会经过该分支，info 级会让默认部署每次写入多一行日志；其余六类与 per-target 行为 info 级，计数不受日志级别影响。fan-out 循环里拿不到 permit 或 lifecycle 已关闭的 target 各记一条带 `target_id` 的 `dropped_target_no_permit` / `dropped_target_lifecycle_closed` 行并累计到第八个计数 `dropped_targets`（覆盖部分 fan-out；后者只在 owner 已销毁的极端情形可达，作为泄漏保护保留）。来源 adapter 的 fallible builder 失败经 `record_invalid_event(event_type)` 记账，它沿用 `try_emit` 的优先级：admission 已关闭记 `dropped_closed`、emitter disabled 记 `dropped_disabled`、否则记 `dropped_invalid_event`，永远不会变成业务错误。`drop_counts()` 返回可序列化快照 `StorageEventDropSnapshot`（8 个 u64），对齐 `PushQueueMetrics` 的「无 metrics crate、原子计数 + 结构化日志」先例，**不新增 HTTP 表面**。drop 行的字段集合限于 `installation_id` / `event_type` / `disposition` / `target_id` / `dropped_targets`——不含 oid、digest、path、URL 或 secret（ADR-WH-02）；消息名与投递行不同，且不含 `category=`，因此进程级 IT 按 `storage_events delivery` + `category=` 计数投递的过滤器不受影响。

## 启动 secret 绑定（WH-11）

`AppContext` 在 vault 就绪、storage 建成后（redis/notification/bootstrap 之前）执行绑定：`enabled=true` 时逐 target 解析 `secret_ref`（只允许 `vault://secret/config/<profile>/storage_events/targets/<id>/hmac#<field>`，与 `config validate` 同一校验），经 `VaultSecretResolver`（caller `startup:storage-events`）取出 `hex:<even-hex>` 密钥并编译 `EventTarget`，再以配置的 connect/request timeout 构造 `HttpsEventTransport`，经 `Storage::set_storage_event_emitter` 安装为唯一应用 owner。任一 parse/namespace/解析/编码失败即启动失败（`MegaError`）；解析值不写回 config snapshot，错误与日志不含 SecretRef URI 或 secret 值（resolver 错误已脱敏）。owner 安装后若构造尾部失败（redis、notification、monorepo bootstrap 等），返回错误前先 `shutdown().await` 该 emitter（幂等；WH-13 外层尾段在正常退出时再调一次）。disabled 时完全不解析，保留默认 disabled emitter。

运维命令同步扩展：`config secret set/check/rotate` 接受 `storage_events.targets.<id>.secret_ref` 字段，vault-path 必须是 `config/<profile>/storage_events/targets/<id>/hmac`；set/rotate 只从 stdin 读值（`--value-stdin`，`printf '%s' "$HMAC" | mega2 ... config secret set ...`），轮换后必须重启服务（无动态热更新）。

CLI 接线已由 WH-13 交付：长运行 service（`http` / `ssh` / `multi`）不再安装直接 `process::exit` 的 Ctrl+C handler。`AppContext` 持有共享 `service_shutdown` CancellationToken；CLI 在 config 加载**之前**就为 `service http|ssh|multi` 安装「只记录」的 Ctrl+C handler（`ctrlc` crate，写入静态 watch channel，进程永不被信号默认终止；一次性命令保留原 `process::exit(0)` handler），`service` 创建 context 成功后用一次性 forwarder 任务把该记录（含已落早的信号）转入该 token（sticky，信号落在任一 server 注册 handler 之前也不丢），forwarder 由清理尾段 abort 回收。context 创建成功后的全部退出路径（subscribe / reload watcher / 参数解析、启动与运行错误、Ctrl+C、正常返回）统一经过 `commands::service` 的异步清理尾段——先按既有优先级停止 reload watcher（原结果不被清理覆盖），再 `shutdown().await` emitter，仅在其完成后才输出 `storage_events_shutdown_complete` 日志（仅类别字段，无 URL / secret / body）。`start_http` 内联轮询 `Serve`（无内层任务：multi abort wrapper 即真正停止监听），主 select 同时监听 ctrl_c 与共享 token（服务外直接调用仍可用）；优雅 drain 有界（30s；超时丢弃 Serve 即停止 accept 循环，残留的连接任务属 axum 既有后台任务，其生命周期重构不在 WH-13 范围：admission 已关闭的 emitter 不受其影响，runtime 收尾时一并回收），serving / drain 超时 / 后台任务错误在全部清理（含 emitter drain）完成后按 serving > drain > 任务错误的优先级作为命令结果返回，干净关停仍 Ok。`service ssh` 等待 token 后 abort 并有界 join 无关停 token 的 SSH server（is_finished 快路径与 abort 后的 join 结果都会保留真实完成/错误，只有预期取消与 join 超时才返回 Ok）；`service multi` 中 ssh 子任务始终立即 abort + 有界 join，http 子任务一律经共享 token 优雅停止——token 触发或 ssh 先完成时给有界优雅窗口，超时再强制 abort + 有界 join；先完成方的结果为整体结果，token 路径保留真实子错误（http 优先于 ssh，abort 取消不算错误）。非服务命令与 `service init` 保持原退出行为（AC7）。进程级证据见 `tests/integration_storage_events_runtime.rs`。

## 来源适配：`repo.push`（WH-03，已交付）

Git B3 真实 `n>0` push 的 `txn.commit()` 成功后、C-segment 前发一次 `repo.push`：scope 只填 canonical `repo_path`，data 为 `push_id,operation_id,ref_name,old_oid,requested_oid,landed_oid`。event_id 按冻结规则派生（`sha256("repo.push\0"+installation_id+"\0"+repo_path+"\0"+operation_id+"\0"+landed_commit_id)` 前 16 字节、UUID v5 布局），同输入稳定、跨安装/仓库/操作/落地 commit 区分；队列 i64 id 不参与身份。协议 receive-pack 与产品 API 写（`land_api_tip_push`）共用同一提交点。净零轮次（`n=0`）、Done replay、attach/merge、CAS/fencing 失败与回滚均不发。投递失败不改变已提交结果。覆盖边界：B3 提交语义见 [`trunk-push.md`](trunk-push.md) 阶段 7。

## 来源适配：`oci.manifest.published`（WH-04，已交付）

OCI manifest 发布在对象 + manifest DB 行 + 可选 tag upsert 全成功后发一次 `oci.manifest.published`：scope 只填 `oci_repository`，data 为 `digest,reference,media_type,size`，`event_id` 为 UUID v4。发布失败、chunk/blob/mount、digest/tag/超限拒绝均不发；重复 PUT 可重复通知；投递失败不改变已提交的发布。详情与崩溃窗口见 [`oci.md`](oci.md)「发布出站事件」。

## 来源适配：`lfs.object.uploaded`（WH-05，已交付）

LFS basic 上传在本次请求实际 `put_stream` 成功后发一次 `lfs.object.uploaded`：scope 三个值全 null（basic 上传没有可信 repo/tenant），data 为 `oid,size,transfer="basic"`；只发给显式 `include_unscoped_lfs=true` 的 target。batch 建行、exists no-op、hash/size 失败不发；presigned 发放与直传不发（无回调，覆盖缺口 DEFER-WH-01）。exists→put 非原子，并发成功上传允许重复通知。emitter 故障不改变上传结果。

## 来源适配：`lfs.media.finalized`（WH-06，已交付）

既有 media finalize 的 finalized manifest 实际 put 成功后发一次 `lfs.media.finalized`：scope 只填服务端 `MediaScope` 的 canonical `repo_path`（HTTP 路径带来的 `.git` 后缀会保留，例如 `/acme/app.git`；`lfs_paths` 必须写成同样形式，不能照抄 `git_paths` 的无后缀仓库路径），data 为 `oid,size,manifest_id,transfer="fastcdc"`。`occurred_at` 取本次 finalize 操作钟（生产 `finalize()` 在入口取 `unix_now()`，测试经 `finalize_at` 注入），与 reassembled 校验耗时同一快照。no-op / 中间步骤 / 中途失败不发；并发 finalize（同进程 `MAX_CONCURRENT_FINALIZE=2` 或跨进程）在 exists→put 窗口内可重复通知。HTTP 认证仍为 `AccessTokenUser` 的 DB access token（匿名/静态 push token 不发且 401）。见 [`fastcdc-media.md`](fastcdc-media.md)「出站事件」。

## 事件投影与过滤（WH-10 / OX-51 / OX-87）

`CommittedEvent` 支持既有四类存储事件（`repo.push`、`oci.manifest.published`、`lfs.object.uploaded`、`lfs.media.finalized`）以及 `plan-20260920` `OX-51`/`OX-87` 新增的出站同步事件 `github_sync.state_changed`（`GithubSyncStateTransition::{Pushed, Parked, Aborted, SelfCompleted}`，未知 transition 拒绝，强制要求 `EventSource::Git` + `EventScope::Git` + 规范 canonical path 且 `scope.repo_path == data.path`；超过 16 KiB 整事件返回 `ProjectionDrop::Size` 不截断，保持既有四类事件 golden 与 scope 校验不变；`OX-60` 在 `storage_event_emitter.rs` 提供确定性 `github_sync_event_id(installation_id, binding_id, committed_generation, transition)` UUIDv5 派生 helper；`OX-138` 提供封闭白名单字段投影 `SyncTransitionSnapshot` → `SafeSyncEventFields`（`project_safe_sync_event_fields`，保留 binding ID、canonical path、可选 outbox ID/reason 及 old/new/observed OID，缺失或非法 canonical path 返回具名错误 `SyncEventFieldProjectionError`）；`OX-88` 提供最小 typed payload builder `build_github_sync_event_payload` 及四态构造器 `GithubSyncEventPayload`，仅接收 `SafeSyncEventFields`、复用 `github_sync_event_id` 与已提交时间戳且不调用 `try_emit`；`OX-139` 提供安全 JSON wire 序列化器 `project_github_sync_event_json(&GithubSyncEventPayload)` 及 `storage_event.rs` 纵深敏感标记拒绝，确保私钥、token、带凭证 URL、stderr 与原始 pack 永不进入 JSON wire；`OX-140` 提供只读脱敏诊断投影 `SafeSyncEventDiagnostic`（`project_github_sync_event_diagnostic` / `log_github_sync_event_diagnostic`），确保诊断日志仅接收 typed payload 的安全投影且不含上述五类敏感原文；`OX-89` 在 `StorageEventEmitter` 提供 `try_emit_github_sync(GithubSyncEventPayload)`，经 `OX-139` 安全 JSON 投影、Git canonical path `git_paths` 过滤、HMAC HTTPS 运输与 `max_in_flight` 有界准入返回 `AdmissionDisposition`（覆盖 `disabled`/`filter`/`capacity` 记账，不读写同步游标或 outbox，既有存储事件路由不变）；`OX-52` 已在 `worker.rs` 的 `complete_push_atomic` 提交后接入 `pushed` 发射（回滚/CAS 失败/no-op 不发，drop 不改变已提交 push 结果）；`OX-112` 已在 `worker.rs` 的发送前 policy abort 新提交 park CAS 后接入 `aborted` 发射（已 parked 幂等/CAS 失败不发，drop 不改变已提交 parked 状态）；`OX-113` 已在 `src/api/router/github_sync.rs` 提供纯资格分类器 `classify_operator_abort_event_eligibility(&AbortCommitResult) -> Option<CommittedAbortTransition>`；`OX-62` 已在 `execute_operator_abort` 接入 `aborted` 发射（无资格不调用 `OX-89` admission，drop 不改变响应与游标）；`OX-114` 已在 `src/api/router/github_sync.rs` 提供纯 `force`/`cursor-reset` 资格分类器 `classify_operator_force_or_reset_event_eligibility`；`OX-90` 已在 `execute_operator_force_with_hooks` 接入 operator `force` 成功 `pushed` 唯一发射（拒绝/远端失败/CAS 冲突/`cursor-reset` 均跳过 emitter，重试沿用 `OX-60` `event_id`）；`OX-93` 已在 `poller.rs` 提供封闭 `CommittedPollTransition` 与 `emit_committed_poll_transition`（仅由已提交的 `OX-100` 自完成与 `OX-92`/`OX-127` park 构造，分别发一件 `self_completed`/`parked`，`OX-127` 无 outbox ID 仍以已提交 `generation` 经 `OX-60` 生成稳定 `event_id`，drop 不影响游标））。投影结果为固定 envelope：`schema_version=1`、`event_id`、`event_type`、`occurred_at`、`source`、`scope{tenant_id,repo_path,oci_repository}`、`data`。超过 16 KiB 整事件丢弃，不截断。不含 actor、raw、object key、URL。

路径过滤：仅 `/` 可表示全树；其它过滤为 `p==f` 或 `p.starts_with(f + "/")`。非法 canonical path 丢弃。OCI 精确匹配；Agent 为 tenant 集合与 repo 集合的交集；LFS unscoped 仅 `include_unscoped_lfs=true`。

## 地址策略（WH-12）

每次 POST 只解析一次 DNS。解析结果必须全部为公共地址：loopback、RFC1918 私网、link-local、metadata（`169.254.169.254` / `fd00:ec2::254`）以及混合公共+受限结果一律拒绝。连接钉扎到本轮已验证的 IP，TLS SNI / hostname 仍使用原域名，发送时不再解析。生产路径没有把公共 IP 映射到本机的开关；测试用注入 resolver/pin。

`config/config.toml` 只保留注释块。`config/config-storage-only.toml` 写 `[storage_events] enabled = false` 占位，**禁止**提交可用 HMAC secret。

全部 `[storage_events]` 字段均为 restart-required：热更新只报告、不把候选值写入现有 Config 快照。

## 形态门

| 形态 | `enabled=true` |
|---|---|
| review（无 `git.push_auth`） | `config.validate` Err |
| storage-only `push_auth=token` | 接受（仍须 `installation_id`） |
| storage-only `push_auth=none` | 接受（仍须 `installation_id`） |

disabled 仍拒绝未知字段、重复 target id、非法 id 字符与空 `events`；跳过 SecretRef 解析与连通性检查。
