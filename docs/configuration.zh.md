# Mega2 配置参考

[English](configuration.md) · 中文

本文是 mega2 配置系统的导览与运维参考，涵盖加载顺序、密钥管理、热加载、配置分区、启动校验与 `config validate`。逐键的带注释样例以 [`config/config.toml`](../config/config.toml) 为准，本文不重复列出所有键值。仓库行为见[使用指南](./user-guide.zh.md)，部署步骤见[部署指南](./deployment.zh.md)。

配置模块在 `src/config/`（loader / model / source / expand / secret / validate / reload）。全局 flag 为 `--config <path>` 与 `--profile <name>`（等价环境变量 `MEGA_CONFIG` / `MEGA_PROFILE`）。

## 1. 加载顺序与来源

基础配置文件按以下顺序取**第一个命中**（`src/config/loader.rs`）：

1. `--config <path>`（CLI，来源名 `cli`）
2. `MEGA_CONFIG` 环境变量（`env`）
3. `./config/config.toml`（当前工作目录，存在才命中，`cwd`）
4. `$MEGA_BASE_DIR/etc/config.toml`（`global`）
5. 以上全无 → 生成默认配置写入 `$MEGA_BASE_DIR/etc/config.toml`（`default_generated`）

只读 / 需既有配置的命令（如 `config validate`、`service init`）走 `load_readonly` / `load_existing`：第 1、2 条指名的文件不存在则直接报错，且**不会**生成默认配置——不会在它要观察的系统上留下副作用。

**Profile**：`--profile prod`（或 `MEGA_PROFILE=prod`）选取基础配置旁边的兄弟文件 `config.prod.toml`（由基础文件名派生：`<stem>.<profile>.<ext>`）。profile 名只允许 ASCII 字母 / 数字 / `-` / `_`；文件不存在即报错。CLI 的 `--profile` 优先于 `MEGA_PROFILE`。合并顺序：**基础文件 → profile 文件 → 环境变量**（profile 在 env 之前合并，env 永远最后胜出）。

**容器配置。** 镜像以 UID/GID `10001:10001` 运行，默认 `MEGA_CACHE_DIR=/var/lib/mega2/cache`。配置文件须可读，数据与缓存目录须可写。默认命令不传 `--config`。将 `MEGA_CONFIG` 设为 `/etc/mega2/config.toml`（默认 trunk）或 `/etc/mega2/config-review.toml`（review），只读挂载相应文件。确认没有环境变量覆盖推送策略，再按[部署指南](deployment.zh.md)检查 `/api/openapi.json` 中的 `/api/v1/cl/list`，仅 review 提供此路由。

**环境变量覆盖**：模式为 `MEGA_<SECTION>__<KEY>`，双下划线是层级分隔符（`src/config/source.rs`）。示例：

```bash
MEGA_DATABASE__DB_URL='postgres://mono-pg:5432/mono' \
MEGA_OAUTH__ALLOWED_CORS_ORIGINS='https://app.example.com,https://app2.example.com' \
  mega2 --config /etc/mega2/config.toml service http
```

**严格模式**：未知字段与已移除字段在解析期即被拒绝（`reject_unknown_fields`），不会静默忽略——例如旧 `[mail]` 段、`[monorepo].merge_writer` 残留都会拒绝启动。`config validate` 以 warning 报告被忽略的兼容性字段（不打印密值），自动化中可用 `--deny-warnings` 将其升级为失败。

## 2. 密钥管理

凭据不写进提交的 `config.toml`。两种注入方式：

- **SecretRef**：`vault://secret/<name>#<field>`，由内嵌 Vault（`libvault` crate + `src/contract/vault/`，契约见 [`refactoring/vault.md`](./refactoring/vault.md)）解析。`SecretRef` 的 `Debug` / `Display` 恒为脱敏的 `vault://secret/***#***`，错误文本不含真实路径与值。
- **文件挂载**：`${file:/run/secrets/xxx}` 在加载期展开为文件内容（`src/config/expand.rs`）。含 `${file:...}` 的值只能由占位符与字面文本组成，不得与 `${var}` 混用；未闭合的 `${file:` 同样被拒绝。

可用 mega2 Vault 托管的配置密钥字段（`config secret` 只接受这些，见 `src/commands/config.rs`）：`redis.url`、`notification.webhook.token`、`object_storage.s3.access_key_id`、`object_storage.s3.secret_access_key`、`storage_events.targets.<id>.secret_ref`。**数据库凭据被刻意排除**——它是 Vault 自身的引导依赖，必须留在部署 / 环境密钥里。每个字段有固定命名空间 `config/<profile>/<suffix>`（如 `config/prod/redis/url`），`config validate` 只校验形状不解析。

```bash
# 生成规范 URI（不接触 Vault）
mega2 --config /etc/mega2/config.toml config secret ref \
  --vault-path config/prod/redis/url --field value

# 写入 / 轮换（值只从 stdin 读，--value-stdin 必需）
printf '%s' "$REDIS_URL" | mega2 --config /etc/mega2/config.toml \
  config secret set redis.url \
  --vault-path config/prod/redis/url --field value --value-stdin
mega2 --config /etc/mega2/config.toml config secret rotate redis.url \
  --vault-path config/prod/redis/url --field value --value-stdin < /run/secrets/new-redis-url

# 校验可解析（不打印值）
mega2 --config /etc/mega2/config.toml config secret check redis.url \
  --vault-path config/prod/redis/url --field value
```

`rotate` 之后需重启消费该密钥的服务；新发生的解析与 `config validate --resolve-secrets` 立即用新值。

**Vault 运维**（`config vault *`，均走 VaultBootstrap 加载，不启动服务）：`reset`（重建，破坏性，需 `--force`，旧 core key 自动备份）、`rekey`（重切 unseal shares，需 `--force`；注意只重切当前 KEK 的份额，旧份额集仍可解封，要使旧份额失效需完整 KEK rotation）、`backup <destination>`（导出 core key + `.meta.json`）、`restore <source>`（覆盖 core_key.json，需 `--force`，恢复后立即验证可解锁）。

**Vault 密钥路径**。完整配置与 Vault 最小引导配置都读取 `[vault]` 中的 `core_key_path`。建议使用绝对路径，避免服务和运维命令因工作目录不同而访问不同的密钥文件。空字符串或纯空白会被拒绝。支持 `--key-path` 的运维命令优先使用该参数，其次为 `MEGA_VAULT__CORE_KEY_PATH`、配置文件中的 `vault.core_key_path`，最后才是 `MEGA_BASE_DIR` 下的 `vault/core_key.json`。更改路径需要重启，不会自动迁移密钥。切换前核实密钥对应当前数据库，并同步更新所有副本。见[只读挂载示例](deployment.zh.md)。

**[vault.audit]**：密钥读写审计，默认开启。`sink = "tracing"`（默认，`vault_audit` target，不可失败）或 `"file"`（追加式 JSONL、逐条 fsync，需配 `file_path`）；`fail_closed = true` 时审计落盘失败会使密钥操作本身失败（默认 false，fail-open）。审计记录只含操作、逻辑名、结果与调用方，**永不含密值**。

## 3. 热加载

服务运行期间 `ConfigReloadWatcher` 以 **5 秒轮询**（`src/commands/service/mod.rs` 的 `CONFIG_RELOAD_POLL_INTERVAL`）监视基础配置与 profile 文件的 mtime/长度变化。候选配置先过完整 `Config::validate`，非法即拒绝并保留当前快照；合法则按字段分流（`src/config/reload.rs`）：

**可热生效**（`applied_fields`，订阅者 apply 失败会整体回滚、不发布新快照）：

- `log.level` / `log.print_std` / `log.with_ansi`
- `artifacts_gc.interval_secs` / `grace_secs` / `batch_limit`；`artifacts_gc.enable` 仅 **true → false** 热生效，false → true 需重启
- `buck.cleanup_interval` / `completed_retention_days`；`buck.enable_session_cleanup` 仅 **true → false** 热生效，从 false 开启需重启
- `notification.enabled`（notification 段快照整体热替换；enabled 翻转计入 applied）
- `views.worker_interval_secs` / `batch_size` / `max_append_walk` / `sync_catch_up_commits` / `max_filters` / `max_concurrent_cold_starts` / `register_rate_per_token`

**其余全部字段**（`database.*`、`vault.core_key_path`、`redis.url`、`base_dir`、`monorepo.*`、`git.*`、`pack.*`、`lfs.*`、`blame.*`、`object_storage.*`、`oauth.*`、`storage_events.*`、`github_sync.*`、`views.enabled`、`views.allow_anonymous_register`、`buck` 上传限额、`vault.audit`、`cedar.enforcement`、`bot_auth.*` 等）变更只记入 `restart_required_fields`，日志可见，快照不更新——需重启进程生效。热加载不会把新密值写回快照，也不会在混合热字段重载中降级或改写运行态的 `cedar.enforcement` 与 `bot_auth` 快照，报告里也不出现密值。

## 4. 分区指南

每节给出一行用途与关键条目；完整注释与默认值以 [`config/config.toml`](../config/config.toml) 为准。除第 3 节列出的白名单外均为 restart-required。

- **`base_dir`**（顶层）：数据根目录（日志、本地对象、LFS、缓存），可用 `MEGA_BASE_DIR` 覆盖；样例中 `${base_dir}` 占位符在各路径字段展开。
- **`[log]`** 控制 tracing 日志。`level`（trace 到 error）、`print_std` 和 `with_ansi` 可热加载。`format` 默认 `"text"`，只接受 `"text"` 和 `"json"`，变更后需重启。集群采集容器日志时设置 `MEGA_LOG__FORMAT=json` 和 `MEGA_LOG__PRINT_STD=true`。若 `print_std = false`，日志写入缓存目录下的 `logs/`，按小时滚动。JSON 模式下，每条日志占一行，两种输出都禁用 ANSI 颜色。`with_ansi` 只影响标准输出上的文本日志。使用 Rust 结构体字面量构造 `LogConfig` 时需指定 `format`，也可用 `..LogConfig::default()` 补齐。
- **`[database]`**：仅支持 PostgreSQL（`db_type = "postgres"`）。`db_url`、连接池 `max_connection` / `min_connection`、`acquire_timeout` / `connect_timeout`、`sqlx_logging`。凭据用 `MEGA_DATABASE__DB_URL` 注入，不走 Vault SecretRef。
  - `auto_migrate` 默认为 `true`，可用 `MEGA_DATABASE__AUTO_MIGRATE=false` 关闭，变更需重启。关闭后启动只读核验迁移历史、队列控制行和元数据表族。应用运行期间仍需要正常的读写权限。详见[部署指南](./deployment.zh.md)。
  - Rust 源码迁移时，使用完整字段构造 `mega2_core::config::DbConfig` 的调用方须补上 `auto_migrate: true` 才能保持原行为。使用 `..Default::default()` 的构造和省略该字段的 TOML 文件会自动采用此值。
  - 启用自动迁移时，`acquire_timeout` 同时限制连接池获取和启动迁移锁等待。主配置和评审样例为 3 秒，内置默认值为 5 秒。
- 启用 **`[mst2]`** 快照时，review 模式必须配置 `auth_token`，任何模式下已配置的令牌都不能是空白值。更换令牌后必须重启服务。重载报告在 `restart_required_fields` 中列出字段名 `mst2.auth_token`，不显示令牌值。TOML `mst2.auth_token` 与环境变量 `MEGA_MST2__AUTH_TOKEN` 的输入格式不变，环境变量优先。配置调试与序列化输出会遮盖该值。Rust 调用者需将 `Mst2Config.auth_token` 从 `Option<String>` 改为 `Option<SecretString>`，用 `mega2_core::config::secret::SecretString::new` 显式构造。只在鉴权边界调用 `.expose_secret()`，禁止记录明文。`mst2.writer_epoch` 默认为 `1`，须为正有符号 64 位整数（`>= 1`），变更需重启生效（计入 `restart_required_fields`）。先停旧写入器再执行 `service advance-writer-epoch --yes` 推进数据库纪元，随后以匹配的 `mst2.writer_epoch` 启动新写入器。`mst2.publication_enabled` 默认为 `false`（保持临时按 tip 序号模式），变更需重启生效（计入 `restart_required_fields`）。
  - `mst2.reclamation_mode` 默认为 `"derived_only"`：只回收 MST/2 派生数据（帧缓存、临时文件和受保护的元数据图），从不删除共享的 Git 原始 blob。`"derived_and_shared_git"` 还允许删除共享的 Git 原始 blob，但每个对象都必须先经 `GitRetentionPort` 证明已没有任何快照、prepare、活跃租约、LIVE 保留节点或活跃定位器代次引用它。该模式要求 `mst2.enabled` 和 `mst2.publication_enabled`；未接入端口（例如非 PostgreSQL 存储）时服务拒绝启动，而不是只发警告。变更需重启。
  - `mst2.max_retention_bytes` 默认不设置（不限）。设置后，若新的 prepare 会让保留字节数超过该上限，服务以 `TEMPORARY_UNAVAILABLE`（消息以 `SPACE_PRESSURE` 开头）拒绝这次 prepare，不会为腾出空间而回收活跃租约仍覆盖的数据；已提交 prepare 的重放不受限制。不能设为 `0`。变更需重启。
- **`[monorepo]`**：`import_dir`（默认 `/third-party`，ImportRepo 多分支例外）、`admin`、`root_dirs`（初始化目录）、`object_format`（默认 `sha1`；`sha256` / `blake3` 为 Libra 扩展）、`push_policy`（默认 `trunk`，需显式设置 `git.push_auth`；review 形态示例见 [`config-review.toml`](../config/config-review.toml)）和 `max_push_commits`（trunk 推送链上限）。目录生成细节见 [`manual/monorepo-init.zh.md`](./manual/monorepo-init.zh.md)；完整配置项见 [`config/config.toml`](../config/config.toml)。
  - **路径校验：**`config validate`、服务启动和热重载候选使用同一套校验，并在失败时指出字段。
    - **`root_dirs` 条目：**每项必须是唯一的单组件目录名：不得含 `/`、`\` 或 NUL；不得为空、`.` 或 `..`；不得有首尾空格；也不得与保留根条目重名（`.cedar`、`.mega_cedar.json`、`.buckroot`、`.buckconfig`、`.git`，大小写不敏感）。`.view`、`.filter` 同样不能作为 `root_dirs` 条目或 `import_dir` 首段，且按大小写精确匹配。
    - **`import_dir`：**必须是规范的绝对非根路径，不得有尾斜杠、`//`、`.` 或 `..` 路径段、NUL 或 `\`；其首组件必须列在 `root_dirs` 中。`import_dir` 下的路径始终按 ImportRepo 语义处理，即使 `root_dirs` 中有同名项。
    - **生效时机：**`root_dirs` 只在首次初始化时创建目录；之后修改需要重启，也不会增删已初始化仓库的目录。详情见[初始化手册](./manual/monorepo-init.zh.md)。
  - **视图保留名：**`.view`、`.filter` 是视图 URL 保留名，按完整首段与大小写精确匹配；`.viewer`、`.View` 不受影响，且此规则与 `[views].enabled` 无关。
    - **写入与推送：**路径开通和产品写对首段为它们的路径返回 `MONO_PATH_INVALID`，trunk 形态下创建这类路径的 Git 推送同样被拒绝；review 形态推送不经过这一创建分类，这类路径上已有的 `mega_refs` 行由下述启动检查拦截。视图 URL 入口上线后，此类 Git URL 由视图入口应答，不再进入 Monorepo 分派。
    - **启动检查：**`enabled = true` 时，HTTP 与 SSH 在绑定监听前检查根树顶层条目和全部 `mega_refs`（不论 ref 名、是否 CL、path 是否带前导 `/`）；命中或读不到根树即拒绝启动，`enabled = false` 时不检查。
    - **错误信息：**冲突错误逐项以 Rust `{:?}` 引号转义列出 `root tree entry "<名字>"` 或 `mega_refs path "<path>"`，并含 `[views] enabled = false`、`docs/configuration.md` 与 `View reserved names`；错误不含任何从配置读取的值。
    - **已有冲突与升级：**根树或 `mega_refs` 已有冲突没有受支持的移除入口：这类部署只能保持 `enabled = false`，本计划不提供清理 SQL。升级后 `root_dirs` 含 `.view`、`.filter` 的配置会被拒绝，须先改名或移除；已初始化根树不会随配置变更。
- **`[monorepo.rename]`**：diff 分类的移动 / 改名检测：`similarity_threshold`（0-100）、`rename_limit`（0 = 不限制）。
- **`[pack]`**：receive-pack 解码资源。`pack_decode_mem_size` / `pack_decode_disk_size`（支持 K/M/G、KiB/MiB 与百分比）、`pack_decode_cache_path`、`clean_cache_after_decode`、`channel_message_size`、`save_entry_concurrency`。
  - Linux 上，`pack_decode_mem_size` 的百分比和小数比例按宿主机内存与当前 cgroup 至挂载根之间各级可见内存上限的最小值计算。v2 读取 `memory.max`，v1 读取 `memory.limit_in_bytes`。Linux 进程首次按比例初始化解码预算时读取一次，原地修改上限后请重启进程。非 Linux 或探测不到有限上限时按宿主机内存计算。TOML 可写 `"25%"` 或 `"0.25"`。使用环境变量时请写 `MEGA_PACK__PACK_DECODE_MEM_SIZE=25%`，裸小数会被解析为浮点数而无法加载。默认值 `"4G"` 是绝对值，小内存 Pod 需显式调低，参见[部署指南](deployment.zh.md)。
- **`[lfs]`**：`[lfs.ssh].http_url`（SSH 传输的 href 底座，LFS 文件仍走 HTTP）、`[lfs.local].lfs_file_path`。trunk 下 LFS 鉴权随 `git.push_auth`，见 [`deploy-trunk.md`](./deploy-trunk.md) §6。
- **`[object_storage]`**：Git blob / LFS / artifact 的全局后端，`storage_type = "local" | "s3" | "s3compatible" | "gcs"`，子段 `[object_storage.s3]`（region / bucket / access_key_id / secret_access_key / endpoint_url）、`[object_storage.gcs]`、`[object_storage.local]`。后端经 `build_object_storage` 构建，契约见 [`refactoring/orbit.md`](./refactoring/orbit.md)。`config validate` 拒绝 access_key_id / secret_access_key 里的 `vault://` 值——bootstrap 凭据用 env / profile / 部署密钥注入。可选的 `object_storage.s3.public_endpoint_url`（仅 `s3compatible`）指定 presigned URL 的签名主机，使访问不到 `endpoint_url`（如 compose 网内地址）的客户端也能跟随 artifacts 与 LFS 的 presigned URL；它必须是不带凭据、query、fragment 与路径的 http(s) origin，变更需重启。
- **`[oauth]`**：website Better Auth 会话校验。`website_api_base_url`、`session_cookie_names`（省略走 Better Auth 默认 cookie 名）、`allowed_cors_origins`（空则用内置开发默认值；env 覆盖为逗号分隔列表）。信任边界见 [`refactoring/website-auth.md`](./refactoring/website-auth.md)。
- **`[blame]`**：大文件阈值与遍历资源：`max_lines_threshold`、`max_size_threshold`、`default_chunk_size`、`max_commits_in_memory`、`enable_caching`。
- **`[redis]`**：`url`。缓存 / 分布式锁 / snowflake worker 租约等；可作 Vault SecretRef 托管。
- `MEGA_SNOWFLAKE_DOMAIN` 默认为空。独立或克隆集群共享 Redis 和同名 PostgreSQL 端点时，分别设置稳定的唯一值。割接与运行时必须一致。修改它会改变数据库摘要。见[数据库准入与发号](deployment.zh.md#snowflake-发号进程)。
- 存量部署、克隆库和无法证明无签发历史的环境请在所有构建完整应用上下文的进程上设置 `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true`，包括服务副本和运行 `authz bootstrap-admin` 或 `debug storage-smoke` 的一次性任务，要求显式割接。仅变量未设置或值为 `false`（忽略大小写）时允许[首次迁移自动登记](deployment.zh.md#snowflake-发号进程)。其他值均关闭自动登记。
- 自动登记要求完整应用先迁移空目录。若其他命令先触发迁移，请在独立初始化或启动前按[显式割接步骤](deployment.zh.md#snowflake-发号进程)核实历史。`service migrate --confirm-snowflake-cutover` 使用当前配置的直连 Redis 地址。普通 `service migrate` 不访问 Redis。
- 单库[历史恢复](deployment.zh.md#snowflake-发号进程)仅在停写、排空和审计后为确认命令加 `--recover-snowflake-through <epoch_ms>`。该值为 UTC Unix 毫秒，不写入配置。
- 共享域只在首库换代。后续库用同一上界并加 `--join-snowflake-generation <uuid>`。全部登记完成前不得发号。
- 若 `redis.url` 是 Vault 引用，普通迁移不解析该引用。显式确认遇到未解析引用时会返回 `snowflake_redis_override_required`。仅给该迁移进程安全注入指向相同实例和逻辑库的 `MEGA_REDIS__URL`，详见[部署步骤](deployment.zh.md#snowflake-发号进程)。每次确认、恢复或加入前核对实例、端口和逻辑库，命令退出立即撤销临时覆盖，随后用原引用启动。
- 运行 `mega2 config validate --deny-warnings --show-sources` 可检查环境变量名称。严格模式识别运行时变量 `MEGA_SNOWFLAKE_DOMAIN` 和 `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER`。只有以大写 `MEGA_` 开头的未知名称才会触发这项检查。前缀缺失或大小写错误时，请直接核对部署中的变量名。该命令不检查 Redis 登记状态。
- 请将主机、端口与库名直接写在 PostgreSQL URL 的主机部分和路径中。查询参数中的 `host`、`hostaddr`、`port` 或 `dbname` 会改变实际连接目标，Snowflake 准入会拒绝这些写法。省略端口时按 SQLx 使用有效的 `PGPORT`，未设置或无法解析则使用 5432。割接与服务应显式写出相同端口。
- Kubernetes cutover Job、Compose `mega2-snowflake-cutover` 和应用 Pod 的规范化 `host:port/dbname`、当前 schema 及 `MEGA_SNOWFLAKE_DOMAIN` 必须一致。不要混用直连主库与 PgBouncer 或其他别名。`snowflake_db_id` 取决于以下七个输入，详见[割接与恢复](deployment.zh.md#snowflake-发号进程)。

  | 输入 | 何时重新核对 |
  | --- | --- |
  | 数据库 OID、`current_database()`、`current_schema()` | 新建还原库、升级、改名或改变搜索路径。原地恢复可保留相同身份。 |
  | `seaql_migrations` 首条记录的 `version` 和 `applied_at` | 按 `applied_at`、`version COLLATE "C"` 升序选首行。重建迁移记录可能改变身份，正常追加较晚记录不改变首行。 |
  | 规范端点与 `MEGA_SNOWFLAKE_DOMAIN` | 主机转小写，端口取有效值，库名路径按百分号解码。迁主机、换端口、改库名或更换隔离域后重算。物理克隆可保留全部字段，独立克隆须核实隔离域。 |

- **`[buck]`**：Buck 上传 API：会话与文件限额（`session_timeout` / `max_file_size` / `max_files` / `max_concurrent_uploads`）、服务端并发限流（`upload_concurrency_limit` / `large_file_concurrency_limit` / `large_file_threshold`）、会话清理任务（`enable_session_cleanup` / `cleanup_interval` / `completed_retention_days`，部分热加载，见第 3 节）。
- **`[artifacts_gc]`**：无引用 artifact blob 的 GC（`enable` / `interval_secs` / `grace_secs` / `batch_limit`），默认关；运行中调参热加载，从关闭到开启需重启。
- **`[views]`**：实验功能，用于确定性历史投影，默认关闭。`enabled = true` 要求 `monorepo.push_policy = "trunk"` 与 `monorepo.object_format = "sha1"`；字段与缺省值见 [`config/config.toml`](../config/config.toml)。
- **`[notification]`**：`enabled` 全局开关（热加载）；可选 `[notification.webhook]` 出站通道（`url` 非密，`token_ref` 为 SecretRef）。行为与边界见 [`refactoring/notification.md`](./refactoring/notification.md)。
- **`[vault]` / `[vault.audit]`**：见第 2 节。
- **`[cedar]`**：`enforcement = "off" | "shadow" | "enforce"`（默认 off）。trunk 形态必须为 `off`。使用与 ACL 配置见 [Cedar 访问控制指南](./cedar-access-control.zh.md)，生产运维口径见 [`manual/authz.md`](./manual/authz.md)。
- **`[git]`**：Git 协议与产品 API 写的认证。`push_auth`（省略 = OAuth/UserStorage 链，仅 review；`"token"` / `"none"` 要求 trunk）、`[[git.push_tokens]]`（name / token / paths，组件边界前缀授权，token 用 `${file:...}` 或 SecretRef）、`ssh_receive_pack`（storage-only 必须显式 `false`）、`anonymous_access`。完整语义见 [`deploy-trunk.md`](./deploy-trunk.md) §§2–4。
- `[artifacts].enabled` 默认是 `true`。设置 `MEGA_ARTIFACTS__ENABLED=false` 并重启 Mega2，可关闭仓库制品 API 及其后台垃圾回收。已有对象和清单保留，已签发的对象存储 URL 按原有效期到期。
- **`[oci]`**：`enabled` 开关（`/v2` 双重门：storage-only + enabled，缺一只返回裸 404）与 `accept_user_tokens`（默认 `false`）。在 storage-only 形态下，只有 `oci.enabled = true`、`oci.accept_user_tokens = true` 且 `[oauth].website_api_base_url` 非空同时成立时，才挂载 `/api/v1/user/token*` 三条路由并切换到 website 会话；只打开 `oci.enabled` 不挂这些路由，也不切换会话，且 `accept_user_tokens` 不改变 `/v2` 对 `access_token` 的接受。review 形态继续保留既有 `/api/v1/user/ssh` 等路由。`max_upload_chunk_bytes`（默认 `1073741824` 即 1 GiB，必须大于 0，restart-required）限制单个 blob 上传请求体（PATCH 分片、`POST ?digest=` 单体上传、完成 PUT 携带的尾部 body），超限返回 `400 SIZE_INVALID`；docker push 每层只发一次 PATCH，因此它实际就是单层大小上限。请求体在内存中缓冲，取值需结合可用内存，前置反向代理的 body 上限也不应低于该值。见 [`refactoring/oci.md`](./refactoring/oci.md) 与 [`deploy-trunk.md`](./deploy-trunk.md) §10。
- **`[agent_capture]`（已移除）**：旧 Capture HTTP 写入配置已退场。仍携带该节的配置会被显式拒绝而不是静默忽略，`MEGA_AGENT_CAPTURE__*` 环境变量同样被拒绝。Agent 历史改经 scoped traces Git 上传、经 `/api/v1/traces` 查询（见 [traces 协议](./refactoring/traces.md)）。
- **`[storage_events]`**：已提交写入的出站事件（默认关）。`enabled`（要求 storage-only）、`installation_id`（必填、不自动生成）、并发 / 超时 / 优雅关闭数值界、`[[storage_events.targets]]`（id / https url / `secret_ref` HMAC / events / 过滤器列表）。冻结校验规则见 [`refactoring/config.md`](./refactoring/config.md) 与 [`refactoring/storage-events.md`](./refactoring/storage-events.md)。
- **`[github_sync]`**：GitHub 出站同步（默认关）。`enabled`、`ssh_host` / `ssh_user` / `ssh_host_key`、`ssh_key_ref`（SecretRef 字符串，勿写私钥本体）、四个超时、`poll_interval_seconds`（Q4 周期轮询间隔秒数：默认 `60`，合法范围 `10..=3600`，热加载属 restart-required 须重启生效；旧配置未设置该字段时按默认 `60` 加载）、`[[github_sync.bindings]]`（id / path / remote），以及可选 `[[github_sync.operator_tokens]]`（`name` / `token` / `bindings` / `actions`；`bindings = ["*"]` 不暗授权任何 action，`actions = []` 或空 token 列表默认拒绝所有操作且不妨碍启动；重复或空 `name`、空 `token`、未知 binding ID 或未知 action 会在校验与启动阶段直接失败；`config validate --show-sources`、日志与错误诊断仅显示 token `name` 与配置来源，永不输出密值；变更属 restart-required，永不热替换，须重启生效）。见 [`refactoring/github-sync.md`](./refactoring/github-sync.md)。
- **`[traces]`**：traces 归档开关。所有示例 profile 的 `enabled` 都是 `false`。
  - **身份与标签：**`server_id` 是操作者写入的 UUID，只在启用时必填，进程不会自行生成。配置重载和新进程重新初始化都保留这个 UUID。轮换 TLS 证书或凭据不会替换它。`scope` 是可选的操作者标签。这三项变更都需要重启。
  - **协议预算：**协议预算不是配置字段，代码目前把它们固定为下列值。这是契约表里的全部 22 个常量，契约见 [`refactoring/traces.md`](./refactoring/traces.md)。
    - `TracesProtocolLimits::MAX_OBJECT_BYTES`：67108864；`MAX_METADATA_BYTES`：1048576；`MAX_MANIFEST_BYTES`：1048576；`MAX_PACK_BYTES`：536870912；`MAX_DECODED_BYTES`：1073741824。
    - `MAX_OBJECTS`：100000；`MAX_NEW_COMMITS`：10000；`MAX_DELTA_DEPTH`：64；`MAX_TREE_DEPTH`：64；`INGEST_TIMEOUT_SECONDS`：300。
    - `METADATA_LIMIT_DEFAULT`：50；`SEARCH_LIMIT_DEFAULT`：20；`METADATA_LIMIT_MAX`：200；`SEARCH_LIMIT_MAX`：100。
    - `TEXT_BYTES_DEFAULT`：16384；`TEXT_BYTES_MAX`：131072；`QUERY_BYTES_MIN`：1；`QUERY_BYTES_MAX`：256；`QUERY_TIMEOUT_MS`：2000；`RESPONSE_BYTES_MAX`：1048576；`CANDIDATE_FRAGMENTS_MAX`：2000；`SCAN_BYTES_MAX`：8388608。
  - **授权：**`authorize_traces` 按凭据命名空间把静态 push token 和 Mono 账户解析成不同的 stable principal。凭据 id 不是 token secret，也不是提交作者。没有未退役绑定不能读写 traces。匿名 traces 请求被拒绝，普通匿名代码读取保持原语义。未绑定的普通代码凭据仍按原有代码门操作。更新 stream 必须同时是 owner 并具备当前目标写权限。
- **`[bot_auth]`**：委托型 Service Principal Bot 的 HS256 断言验签配置（`X-Mega-Service-Assertion`），默认 `enabled = false`。
  - **全部 8 个字段：**`enabled`（默认 `false`）、`issuer`（默认 `"megaui"`）、`audience`（默认 `"mega2"`）、`kid`（启用时必填且非空）、`hmac_secret`（启用时必填且 ≥ 32 字节；在日志、错误诊断与来源报告中完全遮罩）、`previous_kid` / `previous_hmac_secret`（可选 2 槽轮换键：必须成对配置、`previous_hmac_secret` ≥ 32 字节且 `previous_kid != kid`）、`max_skew_secs`（默认 `10`，合法范围 `0..=30`）。
  - **固定 60s 协议 TTL 与双端 NTP 前提：**断言最大生存期在代码中固定为协议常量 `BOT_ASSERTION_MAX_TTL_SECS = 60` 秒（不开放配置），防止运维误配破坏 `megaui` 固定 60 秒签发契约。部署须保证 `megaui` 与 `mega2` 宿主机维持 NTP 时钟同步且满足 `|clock_megaui - clock_mega2| <= max_skew_secs`，此时撤权后的最坏自然失效上界为 `<= 60 + 2 * max_skew_secs`（默认 `max_skew_secs = 10` 时 ≤ 80s，上限 `30` 时 ≤ 120s）。
  - **2 槽密钥轮换：**滚动切换密钥时，将旧密钥移入 `previous_kid` / `previous_hmac_secret`、写入新的 `kid` / `hmac_secret` 并受控重启；待签发端全部切至新 `kid` 后移除旧槽即可实现零中断轮换。
  - **启动期 fail-closed 约束：**`bot_auth.enabled = true` 时，启动与 `config validate` 强制要求 `monorepo.push_policy = "review"`、`cedar.enforcement = "enforce"`（`"off"` 与 `"shadow"` 均拒绝）、非空 `kid`、≥ 32 字节 `hmac_secret` 及 `max_skew_secs <= 30`。

## 5. 启动期 fail-closed 校验

`Config::validate` 和 `AppContext::new` 会在启动时拒绝不合规配置。trunk / storage-only 模式的 7 项不变式清单以 [`deploy-trunk.md`](./deploy-trunk.md) §1 为准，包括 `cedar.enforcement = off`、没有未关闭的 CL、`push_queue` 中没有非终态记录、显式设置且与模式匹配的 `push_auth`，以及 `ssh_receive_pack = false`。

其他拒绝项包括未知或已移除字段、非法的 `cedar.enforcement` 值、在非 `review` 或非 `cedar.enforcement = "enforce"` 下启用 `[bot_auth]` 或提供弱/不成对的 Bot HMAC 密钥、`monorepo.admin` 中的保留匿名主体、在 storage-only 之外启用 `[oci]` / `[storage_events]`、越界的 `storage_events` 数值、非规范过滤器和不匹配的 SecretRef 命名空间。错误文本遵循 [`errors.md`](./errors.md) 的约定，不包含密钥值。

`[views].enabled = true` 时，服务在绑定监听之前还检查保留名 `.view`、`.filter`；见第 4 节「视图保留名」。

## 6. `config validate`

改完配置先验证再启动服务：

```bash
mega2 --config /etc/mega2/config.toml config validate
# 含 profile 与来源诊断
mega2 --config /etc/mega2/config.toml --profile prod \
  config validate --show-sources
# CI：warning 即失败；密钥引用实际解析（不打印值）
mega2 --config /etc/mega2/config.toml \
  config validate --deny-warnings --resolve-secrets
```

- `--resolve-secrets`：引导 Vault 并解析配置中的 SecretRef，验证可达性与字段存在性；解析结果不打印、不写回。
- `--deny-warnings`：来源诊断（被忽略字段、env 映射问题等）存在 warning 时以非零退出。
- `--show-sources`：打印 base / profile / env 三层的字段来源与覆盖关系；`--format json` 输出冻结的 JSON 模式（含 `cedar.enforcement` 的生效来源）。
- `config init [--output <path>] [--force]`：写出带注释的模板配置，打印后续 `config secret set` 与 `config validate --resolve-secrets` 指引。

`config validate` 走只读加载（第 1 节）：不生成默认配置，指名文件缺失即报错。开发与测试环境的配置约定见 [`development.md`](./development.md)；仓库级约定见 [`AGENTS.md`](../AGENTS.md)。

## 7. 相关文档

- 本套文档：[`quick-start.zh.md`](./quick-start.zh.md) · [`user-guide.zh.md`](./user-guide.zh.md) · [`deployment.zh.md`](./deployment.zh.md) · [`architecture.zh.md`](./architecture.zh.md) · [`contributing.zh.md`](./contributing.zh.md)
