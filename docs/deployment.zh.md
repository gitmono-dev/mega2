[English](deployment.md) · 中文

# Mega2 部署指南

mega2 是面向 Agent 的第二代 Mega 引擎，其 Monorepo 服务是核心能力，Agent Traces 轨迹归档是可选服务面（旧 Agent Session Capture 接口已退场）。mega2 独立运行时默认采用 **trunk / storage-only** 模式，不含内置 Web UI（Libra 命令 `libra mega2 browser` 提供基础的终端目录浏览及受支持的 Tag 操作）；如需包含 Change List、Issue、实时协作文档、聊天与 Agent 会话的浏览器工作区，可将 mega2 以 `review` 模式与开源的 [MegaUI](https://github.com/gitmono-dev/megaui) 工作区组合部署（见 §2.1）。本文说明安装、运行时行为、鉴权和模式切换。仓库与推送规则见[使用指南](./user-guide.zh.md)，配置项以带注释的 [`config/config.toml`](../config/config.toml) 为准。

## 1. 部署形态

默认的独立部署形态是 trunk / storage-only（完整的 MegaUI + Change List 部署使用 `push_policy = "review"`，见 [`config/config-review.toml`](../config/config-review.toml) 与 `*-megaui-compose.yml`）：

- 唯一公开分支 `main`；所有写（git push 与产品 API 写）经 MonoWriteQueue 全局串行化，共享 tip 权威；不注册 CL / issue / reviewer / OAuth user 路由。
- HTTP 表面：Git smart HTTP（`info/refs`、`git-upload-pack`、`git-receive-pack`）、LFS（`/info/lfs`、`/api/v1/lfs`）、storage-only `/api/v1/*`（status、file/blob、file/tree、preview 读，create-entry / delete-entry / move-entry / edit/save、tags 写）、可选 OCI `/v2`（`[oci].enabled`）、可选窄用户 token 路由 `/api/v1/user/token`（`list` / `generate` / `{key_id}`，在 storage-only 仅当 `oci.enabled = true`、`oci.accept_user_tokens = true` 且 `[oauth].website_api_base_url` 非空同时成立时挂载并切换 website 会话；只打开 `oci.enabled` 不挂这些路由、不切换会话，`accept_user_tokens` 不改变 `/v2` 对 `access_token` 的接受；review 形态保留 `/api/v1/user/ssh`）、旧 Agent Session Capture HTTP 表面 `/api/v1/agent-capture` 已退场（路由不再挂载；会话历史经 scoped traces Git 上传、经 `/api/v1/traces` 查询）、Swagger UI `/swagger-ui`、OpenAPI `/api/openapi.json`。
- SSH 仅 upload-pack（clone / fetch / pull）；`ssh_receive_pack` 必须显式 `false`，省略会拒绝启动。
- 写鉴权：`git.push_auth = "token"`（推荐）或 `"none"`（仅限受控网络）。具体配置与 SSH 规则见本指南第 3–5 节。

## 2. Compose 部署

仓库根的 Compose 文件分两类：**正式评估栈**与**测试 / 实验栈**。

### 安装向导与局域网 HTTPS

在本仓执行 `./deploy-local.sh ./macos-orbstack-megaui-compose.yml`。Linux 使用 `./linux-megaui-compose.yml`，纯存储使用同平台的 `*-storage-only-compose.yml`。无参数启动可以交互选择并下载对应配置。启动时可选择简体中文或 English。设置 `MEGA2_DEPLOY_LANG=zh` 或 `en` 可跳过语言菜单。方向键或数字可选择，回车确认，菜单中按 `q` 退出。输入有误时会在原位提示并重新输入。安装阶段逐项显示进度，完整输出写入 `~/.mega2/logs/deploy-local-<时间>.log`（设置 `MEGA2_DEPLOY_DIR` 时位于该目录的 `logs/` 下），失败时显示日志末尾。终端不足 60 列、`TERM=dumb` 或非交互终端时改为逐行输出；设置 `NO_COLOR` 时使用无光标控制的纯文本逐行输出，同时关闭颜色。

1. **部署内容**。选择包含 MegaUI Web 工作区，或仅部署 Mega2 存储服务。传入 Compose 文件或模式会预选对应部署。向导依次展示并要求确认镜像与拉取策略、应用设置和数据卷；每项都可以修改或返回部署设置。数据卷可使用默认 Docker 命名卷，也可设置宿主机根目录或分别设置四个服务目录；更换目录不会自动迁移已有数据。已有卷默认保留，清空必须输入 `wipe`，且不会清除宿主机绑定目录中的文件。接着选择是否启用 Mega2 的 OCI Registry（容器镜像仓库）。默认沿用当前配置，官方配置默认启用。启用后使用 Git/API 端口的 `/v2/`。选择「启用并修改单层上限」可设置可推送的最大镜像层（默认 1G，对应 `[oci].max_upload_chunk_bytes`；也可用环境变量 `MEGA2_OCI_MAX_LAYER_SIZE` 预设，如 `4G`）。该上限内的请求体会缓存在内存中，请按可用内存设置。随后可独立选择 Artifact 存储，默认启用。关闭后保留已有制品，停止提供仓库制品 API。
2. **访问方式**。默认仅此设备。选择其他设备后，向导读取所选 Compose 中 `x-mega-gateway` 的 Nginx 镜像和 HTTPS 端口，并提示绑定网卡与可选域名。
3. **确认安装**。核对项目、数据卷及访问地址，可查看明细或返回前两步修改。只有明确确认才应用设置。已有容器的重建和数据清空在确认页默认选中退出。

选择“其他设备”后，选定一张主机 IPv4 网卡。新部署默认使用私有域名 `workspace.mega2.internal`，也可输入其他域名或输入 `-` 使用 IP；重新部署时沿用上次选择。**安装程序不会自动配置域名解析**：需要在每台客户端的 DNS 或 hosts 中将所选域名解析到这张网卡的 IP。默认 HTTPS 入口是网页 8443、Git/API 9443 和对象 API 10443；纯存储没有网页入口。可以修改端口。协作使用网页同源的 `/collab`。只有 Nginx 监听选定网卡。对象代理保留签名用的 Host 与路径，并沿用存储权限。

向导在最后确认后，默认 `tls.mode=auto-ca` 才生成私有 CA 和带 IP / 可选 DNS SAN 的 397 天服务器证书。客户端需要通过可信渠道取得并信任输出的 `ca/ca.crt`。CA 私钥保存在本机；Nginx 只挂载服务器证书和对应的私钥。重新运行安装器会沿用该项目 CA 并签发新的服务器证书。证书到期前重新运行即可续签。此流程无需公共 ACME 服务或公网 DNS。配置默认位于 `~/.mega2/secrets/<Compose 项目名>/`，备份时请保护其中私钥和令牌。若改用自备证书，按 §22 设置 `tls.mode=custom`。

共享的 storage-only 栈使用持久化的 `push-token` 文件鉴权。MegaUI 使用 review、网站会话及文档 ACL；已登录工作区用户的文档默认权限仍依照 MegaUI 的现有策略，明确指定的只读角色保持只读。网页和协作镜像需要支持 `MEGA_COLLAB_BROWSER_URL` 和 `MEGA_COLLAB_AUTHZ_URL`。脚本验证内网健康和镜像能力后才启动 Nginx。切回“仅此设备”并确认重建后，安装器关闭本项目的旧入口，可选择保留卷。

本地联调可以先从同一份 MegaUI 源码构建网页、协作和数据库初始化镜像，标记为同一个非 latest 标签。使用 `MEGA2_DEPLOY_PULL_POLICY=missing ./deploy-local.sh ./macos-orbstack-megaui-compose.yml`，在第一步选择「调整镜像」并填入该标签。默认策略为 `always`。

在仓库根目录执行 `./deploy-local.sh --self-test-gateway` 可以离线验证两种系统和两种部署模式的 Compose、证书和端口配置。此检查需要 Docker Compose CLI、Python 3 和 OpenSSL。真实启动还需要可用的 Docker 引擎。

### Docker 引擎预检（DL-09）

`dl_engine_snapshot` 根据 `DOCKER_HOST` 与 `DOCKER_CONTEXT` 解析当前 Docker 端点。只设置其中一个时使用该选择器；都未设置时回退到 `docker context inspect`。由于 Docker CLI 会让显式的 `DOCKER_CONTEXT` 覆盖 `DOCKER_HOST`，只要两者同时设置，快照就会**同时**解析两个选择器；解析结果不同时以 `ENGINE_SELECTOR_CONFLICT` 失败关闭。仅接受通过本地 Unix 套接字提供 Linux 容器的引擎；所选 context 的端点为远程时以 `REMOTE_ENGINE` 拒绝。一次操作固定保存端点、`DaemonID`、`ServerAPIVersion` 和模式。每次变更前将该 JSON 传入 `dl_engine_check`，并将 Docker/Compose 调用固定到该端点（`--host`）；发生漂移时立即停止，重新预检。切勿改换进行中安装的目标。

Linux 区分 rootful、启用 `userns-remap` 的 rootful 以及 rootless。安全选项未知或冲突时阻断操作。macOS 需选择 OrbStack，确认 `orbctl status` 返回 Running。探针使用 `busybox:1.36`，**仅在本地缺失时**才拉取：`MEGA2_DEPLOY_PULL_POLICY=never` 会拒绝拉取并提示预先备好 `busybox:1.36`，`MEGA2_DEPLOY_PULL_POLICY=always` 则即使已缓存也强制刷新。拉取最多允许 45 秒。随后在运行时禁止拉取并启动短时容器，在**该容器内部**以三次尝试解析其独有的 `.orb.local` 名称，然后移除容器。若缺失镜像的拉取失败，本地 `busybox:1.36` 镜像缓存仍可能已经变化，除非设置了 `MEGA2_DEPLOY_PULL_POLICY=never`。解析失败时请检查 OrbStack DNS 设置及 VPN 解析顺序。

安装器宿主检查在任何变更前执行 `dl_engine_snapshot`（`run_py platform snapshot`），并在**每一个**变更边界前用 `dl_assert_engine_pin` 立即复核：每次 `docker rm -f`、`docker compose down -v`、每次 `up`、每次 `restart`、旧容器删除循环的每一轮迭代，以及宿主机文件发布之前。`DaemonID` 或端点变化会在变更**之前**干净中止。Docker 与 Compose 命令固定到已保存的端点；凭据与端口读取辅助函数在执行时导出 `DOCKER_HOST` 为该端点并取消 `DOCKER_CONTEXT`，因此任何辅助函数都无法在两次校验之间漂移到其他 context。`MEGA2_DEPLOY_HOST_OS`（`Linux` 或 `Darwin`）可覆盖探针检测到的宿主操作系统，从而使同一套检查能在任一平台的伪造引擎下运行。操作者可用 `./deploy-local.sh platform snapshot` 重复同一固定，并将保存的 JSON 经标准输入传给 `./deploy-local.sh platform check`。探测失败时输出 `PLATFORM_PREFLIGHT`、`ENGINE_DRIFT`、`ENGINE_SELECTOR_CONFLICT`、`REMOTE_ENGINE` 或 `UNKNOWN_UID_MAP`；除缺失镜像拉取失败后可能留下的 `busybox:1.36` 缓存外，不改动宿主。`./deploy-local.sh platform snapshot --dry-run` 只读取 context 和 info。资源与 Compose 检查以 `platform-preflight` 和 `platform compose` 分发（见下方 DL-59）。可写绑定探测为 `platform volumes`（见下方 DL-10）。

### 资源与 Compose 检查（DL-59）

`dl_resources`（`./deploy-local.sh platform-preflight`）从标准输入接收资源预算 JSON。`working_bytes` 是每代除上传外的工作内存，`generation_bytes` 是一代完整磁盘用量。`storages` 列出全部活动宿主路径：`VOL_DIR_RUSTFS`、`VOL_DIR_MEGA2`、`VOL_DIR_POSTGRES`、`VOL_DIR_REDIS` 与 `STATE_DIR`（`storage` 仍是旧调用方使用的第一条路径）。可用内存至少为 `2 × (working_bytes + oci.max_upload_chunk_bytes)`。每个不同的底层文件系统（`st_dev`）上的磁盘余量都至少为 `2 × generation_bytes`。一块宽裕的磁盘不能掩盖另一块已耗尽的磁盘，并且该检查发生在 `install.lock` 之前。按宿主可用内存、Linux 各级 cgroup 剩余额度、引擎内存和 OrbStack VM 可用内存约束内存。安装器在本机运行时，使用宿主 `/proc/meminfo` 与安装进程自身的 cgroup；远程 `ENGINE_ENDPOINT` 不会让这些本地测量代表远端主机。已确认无上限（`max`）或内存控制器未启用时视为不受该约束。缺失或无法解析的嵌套成员关系（例如 `0::/child`）会失败关闭。`check_host` 在 `access.scope=external` 且缺少 `ip`、`ifconfig`、`ss` 或 `lsof` 时，会**先**打印 `platform_probe.warnings`（`diagnostics degraded:`），**然后**才在 `ss` 与 `lsof` 都不存在时中止。端口检查仍然是强制的。

Compose 最低版本为 2.24.4，必须实测 `env_file: !override []` 与 `environment: !override {}` 均能清空。快照分别记录 `pull --policy`、`up`、`run` 的选项。只有 `MEGA2_DEPLOY_PULL_POLICY=always` 才为每个已渲染镜像做在线解析，并可能把它固定到仓库摘要。`missing` 会先执行 `docker image inspect`：本地已经存在的标签（包括未发布的 `dev-local`，以及本地重新构建、远端也存在的标签）保持原样，绝不会被改写成远端摘要。只有本地不存在的镜像才会在线解析。`never` 不访问仓库。解析依次尝试 Buildx、Docker manifest、使用 Docker 配置 Basic 认证及 Bearer 令牌交换的 HTTPS Registry v2。分别保留索引及平台摘要。必须拉取的镜像无法解析时，安装中止。

渲染出的服务级 `pull_policy` 就是所选的 `images.pull_policy`（`always`、`missing` 或 `never`），普通安装不会把它改成 `never`。当 `up --help` 提供 `--dry-run` 时，安装器用不启动容器的方式确认 CLI 覆写：对一个 `pull_policy` 为 `never` 的样例服务执行 `docker compose --dry-run up --no-start --pull always`。计划输出中的 `Pulling` 表示 `--pull` 优先于服务策略，因此只要该标志存在，仅本地的重启就会传入 `--pull never`。若缺少 `up --pull` 或 `run --pull`（`COMPOSE_UP_PULL=0` / `COMPOSE_RUN_PULL=0`），仅本地的操作（`start_gateway`、Cedar 重启，以及策略为 `never` 时 `prepare_host_volume_dirs` 里的 Redis `run`）会加上服务级 `pull_policy: never` 覆写，并在执行前用 `docker compose config` 核对。无法核对该覆写时安装器停止。最初的在线 `up` 保持所请求的策略，不会继承这个仅本地的覆写。

`platform snapshot` 的 `--dry-run` 只允许读取 context 和 info。API 版本可以来自 `/info` 响应头。`./deploy-local.sh platform-preflight --dry-run` 与 `./deploy-local.sh platform compose --dry-run` 不启动探测容器。预算或 Compose 失败时输出 `RESOURCE_EXHAUSTED` 或 `COMPOSE_UNSUPPORTED`，并在 `install.lock` 之前停止。



### 绑定目录权限（DL-10）

向 `dl_volumes`（`run_py platform volumes`）传入固定的 `engine`、渲染后的 Compose `services` 及 `pull_policy`，命名卷保持不变。`busybox:1.36` 辅助镜像与每个服务镜像都遵守该拉取策略：`never` 不拉取，`always` 即使已缓存也拉取，未指定时辅助镜像仍使用 DL-09 的 `missing` 默认。Compose `user` 优先于镜像 `Config.User`。结合账户信息和 `group_add` 确定 UID、GID 及附加组。官方入口以 root 启动时会降权至 postgres（`gosu postgres`）或 redis。Postgres 探测会写入相对 `PGDATA`。请按实际镜像核对 Redis 的 `999:1000` 覆写及 RustFS 的 `10001:10001`。当前 Mega2 默认 `0:0`，声明 KRD-11 非 root 用户的镜像使用 `10001:10001`。

Rootful 身份直接映射；除 `0 0 4294967295` 以外的 rootful UID 或 GID 映射一律拒绝。重映射身份使用从属范围。Rootless 的容器 ID 0 映射到属主，ID 1 起为从属范围。未知 UID 或 GID 映射在创建任何父目录或数据目录之前停止。写入探测中的 `ENGINE_DRIFT` 保持为 `ENGINE_DRIFT`，不会被改写成 `VOLUME_DENIED`。已校验的缺失父目录会在叶子绑定之前创建，并单独跟踪叶子目录是否新建。写入方在挂载点及 `PGDATA` 内创建、重命名并删除临时文件。只有受保护父目录下新建的空独占目录才会修复属主，且修复容器必须先看到经已持有目录描述符写入的令牌。路径被替换时不会执行 `chown`。修复不是递归的。`/var/lib`、`/var/log`、`/var/cache`、`/var/spool` 和 `/private/var` 本身会被拒绝；其下的专用子目录允许使用。

宿主审计日志从探测开始前记录的位置读取。只有指向本次探测路径、`docker-default` 配置或 busybox 进程的新增 AppArmor 或 SELinux 拒绝才会被报告为已确认。无关拒绝不会阻止新建目录的修复，也不会被称为已确认。若已启用 AppArmor 或 SELinux 但没有可读审计日志，探测以含糊原因失败关闭并且不修复。

`compose_gen.apply_volume_mounts` 按相同的角色、目标和源路径合并 `:Z`、`:z` 或 `:ro`，并保留既有挂载选项。过期、重复、缺失或无法对应的记录会被拒绝，不会把另一个目录标成已检查。服务镜像不会被替换成镜像 ID。SELinux Enforcing 下独占可写目录使用 `:Z`，共享可写目录使用 `:z`。只读密钥、证书和配置始终只用 `:ro`。同一目录树同时包含可写与只读挂载时拒绝。

Compose 渲染并固定摘要后，`apply_stack` 将固定引擎和 `services` 经管道传给 `dl_volumes`（`./deploy-local.sh platform volumes`），将返回标签合并进最终 Compose 文件，并在发布或启动前校验。探测失败时不发布 Compose，也不启动服务。该安装路径不再执行固定的 `chown 10001:10001`。未知 UID 或 GID 映射在创建任何绑定前输出 `UNKNOWN_UID_MAP`。写入被拒绝时输出 `VOLUME_DENIED`，仅当新增且与本次探测相关的审计记录确认时才标明 AppArmor 或 SELinux。`./deploy-local.sh platform volumes --dry-run` 输出 `DRY_RUN_FORBIDDEN`，并且不启动探测容器。

### 项目凭据与服务隔离

`MEGA2_DEPLOY_DIR` 指定 `$DEPLOY_DIR`。用 `./deploy-local.sh --set deployment.project_name="$PROJECT" --print-config` 核对 `paths.secrets_dir`（非 `--dry-run` 的 `--print-config` 仅在同时传入 `--secret-file` / `--secret-fd` 时才会以 `0700` 确保创建 `$DEPLOY_DIR/secrets/$PROJECT/`，并在需要创建目录时拒绝空 `paths.secrets_dir`；普通 `--print-config`、`--dry-run` 与 `config show` 保持严格只读）。首次安装为每个未指定的凭据独立生成 32 字节随机数。在 `$DEPLOY_DIR/secrets/$PROJECT/`（`0700`）内，每个服务只读取自己的 `0600` 文件。请备份整个目录并限制访问。CLI 的 `--print-config` / `config show` 输出统一将秘密值（包括 `database.password`、`secrets.*` 与 `database.external_*_url`）脱敏为 `"<redacted>"`（其中 `secrets.*` 键名中的下划线在 JSON 序列化时转义为 `\u005f`，例如 `"secrets.rustfs\u005fsecret\u005fkey"`，标准 JSON 解析器可无损还原键名，同时避免在纯文本检查中与模板默认值子串碰撞），交互安装摘要面板同样将默认测试账号的密码与 HTTP 令牌脱敏为 `"<redacted>"` 并保留私有 `test-account.json` 文件路径。独立执行 `./deploy-local.sh --secret-file database.password=/private/pg` 只校验属主私有的 `0600` 凭据文件并提交 `--unset`，不会启动 Docker 或初始化 `$DEPLOY_DIR/secrets/$PROJECT/`。窄故障预检（`--non-interactive`、`--mode` 与恰好一个 `--secret-file`）会先按 schema 校验秘密键，然后才探测 Docker；不是已声明秘密的键在任何 Docker 调用或日志写入之前返回 `UNKNOWN_OPTION`。只有这条故障形态会探测 Docker；交互安装（`./deploy-local.sh`）在安装锁保护下生成 `$DEPLOY_DIR/secrets/$PROJECT/`（或沿用既有受管 `*.env` 文件）。

使用 Docker Compose v2.30+（支持 `env_file` 的 `format: raw`）。只加载生成的 `deploy-local.compose.yml`。叠加原模板会让显式 `environment` 中的旧默认值覆盖私密配置。PostgreSQL 口令只在构造 DSN 时进行一次 URI 编码，例如 `$%@` 变成 `%24%25%40`。控制字符在写入前即被拒绝。RustFS 和 S3 客户端使用原始密钥。Redis、Nginx 和 RustFS 均收不到 PG 口令。当宿主机或模板残留绑定目录中已有数据时（例如包含 `PG_VERSION` 的 PostgreSQL 数据目录、非空 RustFS 绑定目录，或解析到 `device/subpath` 的 Compose 长格式本地绑定卷 `volume.subpath`，其中非法或符号链接子路径均以 `UNMANAGED_VOLUME`/`UNSAFE_BIND` 失败关闭）：若 `$DEPLOY_DIR/secrets/$PROJECT/` 下已保存完整的绑定卷凭据键集且 DSN 一致，则允许受管的 `keep` 复用（若已保存键集缺失或不完整则以 `UNMANAGED_VOLUME` 失败关闭，DSN 不一致则以 `CREDENTIAL_CONFLICT` 拒绝，对非空未纳管绑定目录执行 `create` 亦以 `UNMANAGED_VOLUME` 拒绝）；而 `wipe` 会始终拒绝残留的非空绑定目录（`UNMANAGED_VOLUME`），因为 `docker compose down -v` 不会清空宿主机绑定目录——请停止并找回原凭据，或先显式清理该绑定目录再全新安装。此外，外部卷（`external: true`，例如来自 `EXTRA_COMPOSE_FILE` 或覆写文件）同样不会被 `docker compose down -v` 删除，因此 `wipe` 会以 `UNMANAGED_VOLUME` 拒绝，全新 `create` 也会将其视为既有数据（需先移除该外部卷或保留并核对原凭据）。若未纳管的非空 Docker 具名卷包含数据，应停止并核对原凭据，或确认 `wipe` 先对所有既有在线凭据文件（含 `website-db-init.env`）完成预检、在删卷前私有暂存并校验完整候选生成、执行 `docker compose down -v` 删除具名卷并校验无残留后再在安装锁保护下逐文件原子替换发布已校验凭据并退场旧服务文件（出错或收到 `INT`/`TERM` 时回滚覆盖 `FINAL_COMPOSE_FILE`、`tls/` 与本次新建的 `ca`/`gateway-*` 发布目录同时保留既有 CA/版本，并解除未引用 `tls-releases/<id>/` 叶证书目录的预留以便在下次成功执行 `prune-releases` 时清理；若回滚未完全成功，则在 `TMP_DIR` 清理范围之外保留经校验的私密恢复备份——优先转移至 `$STATE_DIR/.dl07-recovery.*`，转移失败时保留原 `dl07-bak.*` 目录；若遭遇断电或 `SIGKILL` 等突发中断，重试前须核对完整凭据代际及保留的恢复备份）；在凭据辅助函数（`ensure_project_secrets`）层面，从 `storage-only` 升级到 `megaui` 会生成新增 Web 凭据并保留绑定卷的 PG 与 RustFS 防护（交互向导本身会对既有项目保持 `STACK_MODE_MISMATCH` 模式隔离校验）。切勿删除秘密目录。

### 纳管历史卷

默认续跑与 `keep` 都保留已生效的凭据，且代际完成标记可防止部分 `.env` 写入中断或凭据回滚失败后在重试时绕过历史冲突检查。首次纳管时保留历史基础 Compose 模板、`deploy-local.compose.yml`、`gateway.json`、`test-account.json` 与随机密钥文件（`rustfs-secret`、`rustfs-access`、`postgres-password`、`admin-token`、`auth-secret`、`collab-token`、`mail-token`、`push-token`）。写入 `0600` 分服务 `.env` 文件前，安装器比对解析后的有效来源（若 Compose `environment` 提供了与已验证网站凭据冲突的值则拒绝），通过非回环连接向运行中的 PostgreSQL 发起只读登录并校验 `pg_hba_file_rules` 为口令认证（拒绝回环 `trust` 与不确定规则，包括未验证的 `hostssl`/`hostnossl`/`hostgssenc`/`hostnogssenc` 条目），在不修改持久客户端别名的前提下使用所采 `(access, secret)` 密钥对向项目 RustFS 端点鉴权，并核对适用的容器与辅助凭据（`push-token` 与 `test-account.json`，后者经 PostgreSQL 只读 scrypt 校验而不创建登录会话）。缺项、基线歧义、冲突或探测失败均中止；请恢复可信文件与原服务后再试。`wipe` 不会删除宿主目录数据，也不能证明宿主目录或外部卷为空。顶层 `./deploy-local.sh` 已通过 `app.py` 接入 `--non-interactive --dry-run`（当 `paths.secrets_dir` 或历史部署状态存在时以只读模式执行历史凭据纳管探测且对 `secrets/` 零写入，同时不阻断无历史产物的纯净 `--dry-run` 预览）以及 `--non-interactive --regenerate-secrets`（独立调用 `python3 -I -B scripts/deploy_local/py/secrets_mgr.py` 亦保留为 `--regenerate-secrets`、`--dry-run` 与 `--print-config` 作用域）。两者均会在创建目录或 `install.lock` 前拒绝相互矛盾的 dry-run 参数（无论 `--dry-run` 与 `--set deployment.dry_run=false` 谁前谁后），且 `--dry-run` 与 `--print-config` 均不创建项目目录。`--regenerate-secrets` 会结合已保存的 `deploy-state.json` 存储路径与 CLI/环境变量一起解析有效存储，在 `install.lock` 锁内校验全部有效存储（包括带 `driver`/`driver_opts` 绑定设备的具名卷）并要求仅存在可重建空卷（存在保留数据时返回 `ROTATION_REQUIRED` 拒绝），在 `megaui` 模式下保留已保存的非随机 `WEB_SECRETS`，并在 `storage-only` 模式下原子清理过时的 MegaUI `.env` 文件。

### 保留数据时的 PostgreSQL 换密

非空 `PGDATA` 不会因修改 `POSTGRES_PASSWORD` 而换密。请安排维护窗口，保留原项目、模式和路径。实库轮换期间 PostgreSQL 必须处于运行状态且强制口令认证（非 `trust`），本流程仅适用于保留的宿主绑定 `PGDATA`（精确匹配容器 `PGDATA` 路径，遵循显式 `PGDATA` 环境变量与嵌套挂载，且不让父级绑定挂载覆盖子级具名卷）或外置 PostgreSQL（非空具名卷或非 `PGDATA` 宿主绑定以 `ROTATION_REQUIRED` 中止）。本地轮换前会校验所有必需服务消费文件（`postgres.env`、`mega2.env`，以及 `megaui` 模式下的 `megaui-next.env` 与 `website-db-init.env`）均存在且一致；若项目仍保留 `postgres.env`，则禁止以回环外置目标方式拆分本地代际。若缺失 `postgres.env` 但存在已保存的业务 DSN（包括回环或外置端点），首次轮换必须通过 `--secret-file` 显式传入目标业务 DSN，禁止按文件顺序静默选库或离线覆盖。首次轮换在写入 `secrets-rotation.pending.json` 或执行 `ALTER ROLE` 前，会先校验连通性、旧口令登录、口令认证拦截及可选外置管理连接。显式换密先同步 `0600` 的 `secrets-rotation.pending.json` 及其父目录，再执行带客户端 SCRAM-SHA-256 校验器的 `ALTER ROLE`（不在 SQL 文本中发送明文口令）。通过需要口令校验的新口令直连成功后（区分认证拒绝与结果不明的传输错误；后者保留待决记录并停止而不重发 `ALTER`），安装器逐个原子替换服务文件（并在恢复期间保留纳管标记），最后删除待决记录。`--dry-run` 与 `--print-config` 均对所有秘密值脱敏，不写日志也不改口令（且不允许通过 `--set deployment.dry_run=false` 取消演练；缺少选项值而紧跟另一开关参数时会在建目录前立即拒绝）。对于保留的 macOS OrbStack（`postgres:5432`）或自定义端口的 Linux 项目，`secrets_mgr.py` 会从 `deploy-local.compose.yml` 解析生效端点；如需显式指定或校验目标配置，可使用 `--set deployment.platform=macos|linux`、`--set ports.postgres=<port>` 或 `--set compose.file=<path>` 覆盖参数。顶层 `./deploy-local.sh --non-interactive --regenerate-secrets` 已通过 `app.py` 接入首次换密，而独立 `secrets_mgr.py` 同时支持恢复中断的换密待决记录（恢复时省略 `--regenerate-secrets`）；请在仓库根目录执行：

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" --regenerate-secrets
```

外置 PostgreSQL 须在仓库根目录通过 `0600` 的 `--secret-file` 传入目标业务 DSN（以及可选的具备 `CREATEROLE` 或超级用户权限的管理 DSN），仅轮换匹配的 `(role, host:port)` 目标：

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" --regenerate-secrets \
  --secret-file database.external_mega2_url=/private/external-mega2-dsn \
  --secret-file database.external_admin_url=/private/external-admin-dsn
```

若在提交后中断，保留待决文件，在仓库根目录与相同的 `MEGA2_DEPLOY_DIR` 下以相同的 `-p "$PROJECT"`、`--mode "$MODE"`（以及相同外置 `--secret-file` 参数）重新运行以上 `secrets_mgr.py` 命令（恢复时省略 `--regenerate-secrets`）。若提交前重放恢复发现待决口令与旧业务口令均无法登录（例如外部维护已改密），安装器直接以 `CREDENTIAL_CONFLICT` 中止而不重发 `ALTER`（并在重试前复核管理连接）。确认待决文件已清理，再用更新后的配置重建客户端，并在后续部署前将调用方的业务 DSN 与已发布的 `mega2.env` 安全同步。不要打印待决记录或将后端重置为旧口令。

纳管 `DL-06` 之前的旧具名卷在显式执行 `wipe` 前会继续保持未打标状态：`apply_stack` 通过 `docker_compose up` 调用时会将标准输入重定向自 `</dev/null`（且永不传递 `--yes` 或 `-y`），从而使 Compose 的卷标签不匹配提示（`"Recreate (data will be lost)?"`）安全地默认选择 **No** 而不会挂起。运维人员在交互式终端手动执行 `docker compose -f deploy-local.compose.yml up` 时也必须回答 **No**（`n`）或重定向 `</dev/null`，以免重建未打标卷导致数据丢失。此外，纳管 `DL-06` 之前的部署栈会重建 Compose 默认网络与 `postgres` 容器（源于作用域标签、`env_file` 与重启策略更新）；由于 `mega2` 会将其存储路由主核心模式绑定到 `inet_server_addr()`，当 `postgres` 容器 IP 发生变化时可能导致 `mega2` 启动失败并报错 `qualified family requires its registered primary core schema`，但此时数据卷与凭据均保持完好（可通过保留或恢复已注册的 `postgres` 容器 IP 恢复，或关注 `DEFER-DL-04`）。当 `--regenerate-secrets` 作用于独立执行 `docker compose ... config --format json` 会失败的历史局部 `deploy-local.compose.yml` 覆写文件时，`retained_project` 会通过 `_resolve_base_compose` 解析其基础模板并评估合并后的配置（依次参考 CLI 解析到的 `source` 模板、`--set compose.file=<template>` 或 `$DEPLOY_DIR` 中的官方模板；若存在保留数据或基础模板解析/渲染失败仍以 `ROTATION_REQUIRED` 失败关闭，对无法无损保留的历史 YAML 标签如非默认 `ports: !override` 仍以 `UNSUPPORTED_LEGACY_FORMAT` 拒绝——确认卷为空时请改用全新安装）。

### 外置 PostgreSQL 连接

在安装器主机上准备 `psql`（缺失 `psql` 可执行文件会在创建任何项目文件前以 `PSQL_NOT_FOUND` 失败关闭）。使用 `--non-interactive --set database.mode=external`。每个 DSN 通过单独的 `--secret-file` 提供，保留已有查询参数和百分号编码。`database.sslmode`（`disable`、`allow`、`prefer`、`require`、`verify-ca` 或 `verify-full`）仅在 URI 未指定 `sslmode` 时补充，且即使 URI 已含 `sslmode` 也会校验该参数值。所有 URL 都标为 `secret=True`。`database.external_admin_url` 标记为 `required_external=True`，并在 schema 层对所有形态（含 `storage-only`）强制校验。外置模式从启动图中移除内置 `postgres` 及其依赖和仅由被移除服务独占的顶层卷（若被移除服务与存活服务存在共享物理卷归属歧义则拒绝发布），不创建本地数据库口令。

| 配置项 | 用途 |
|---|---|
| `database.external_mega2_url`、`database.external_views_url` | 必填的业务库与可选的独立视图库 |
| `database.external_admin_url`、`database.external_export_url` | 所有模式都必须提供控制及还原身份，包括 `storage-only`。导出身份可选，默认使用控制身份 |
| `database.external_megaui_url`、`database.external_migrator_url` | 仅 `megaui` 需要的网站业务与迁库身份 |
| `database.external_db_init_admin_url` | 当 `database.external_prebuilt=false` 时仅供 `website-db-init` 建库。若网站目标库尚未创建，预检会通过此身份查询 `pg_database` 确认其不存在，以便 `website-db-init` 创建并迁移；已预建并迁移时用 `--set database.external_prebuilt=true` 移除此服务并直接探测各业务目标库 |
| `database.external_mega2_migrator_url`、`database.external_object_owner_role` | 引擎迁库时使用的专用 DSN 与可选的网站对象属主角色名 |

```bash
./deploy-local.sh --non-interactive --set deployment.project_name="$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control" --print-config
```

顶层 `./deploy-local.sh`（`app.py`）负责在 schema 层强制校验 `EXTERNAL_PG_MISSING_ADMIN_URL` 并输出配置预览（`--print-config` / `--dry-run`）；完整非交互式外置 PostgreSQL 执行（通过 `psql` 探测 `admin`、可选 `export` 与各业务目标库，校验 Compose 服务集合及卷归属是否匹配部署模式及 `database.external_prebuilt`，生成剥离内置库的 Compose，并执行 `docker compose up -d --wait`）在 `app.py` 接入前通过 `secrets_mgr.py` 调用（尚未接入前请勿直接通过不带 `--print-config` 的 `./deploy-local.sh` 执行外置部署）：

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control"
```

业务连接只探测各自目标库（`external_prebuilt=false` 且网站目标库尚不存在时由 `website-db-init` 负责首次建库）。所有启用的库必须位于同一实例。

### 外置 PostgreSQL 角色与写前预检

业务登录组成 `$managed_roles`，不得与 `$control_and_migrator_roles` 中的管理、导出、初始化、迁库和指定属主角色重叠。请先拆分共享角色。使用非超级用户。管理身份须拥有已存在的受管库，并持有 `CREATEROLE` 及对每个受管角色无条件的仅管理授权（`ADMIN OPTION` 且关闭继承，即 `NOINHERIT` / `INHERIT FALSE`，无论是否关联其他库）。所有控制与迁库角色都需对每个已存在的受管库直接授予 `CONNECT`。拒绝 `PUBLIC` 与其他第三方的连接授权。业务角色须能在已存在受管库的目标 schema 中执行 `CREATE`，该 schema 为 `public`。每个已存在的受管库还须包含 `public` schema，其中的全部对象属主均须为非超级用户；已存在的网站对象属主会一并纳入 `$control_and_migrator_roles`（须与 `$managed_roles` 互斥、对所有已存在受管库直接持有 `CONNECT`、可通过网站迁库角色的实际继承、SET ROLE 或管理选项到达，且仅当未用作已配置 DSN 登录身份时允许关闭 `LOGIN`）。引擎迁库连接上限至少为 4 或无限制。当 `database.external_prebuilt=false` 且通过 `database.external_db_init_admin_url` 查询 `pg_database` 确认网站目标库尚未创建时，预检会跳过该未建库的逐库属主、`CONNECT`、ACL、`CREATE` 与 `REVOKE CONNECT` 检查并将其记入 `absent_dbs`，同时继续校验所有已存在的受管库、全部已配置角色及无关库 B 的隔离性。

在完整采样窗口内，安装器通过多条独立只读查询核对角色、成员关系（含实际继承）、依赖、ACL 与会话在采样点的一致性（并在逐库重读 ACL 之后再次重读角色、成员与数据库列表），以排除与无关库 B（不含维护库 `postgres`）共用登录、通过受权组间接关联的成员登录或继承组的情况。`external_pg_lock_state` 保存库级 ACL、设置、角色连接上限、schema 和表的 ACL 前像以及 `absent_dbs`。唯一拟用的封连语句是针对已存在受管库的 `REVOKE CONNECT`，预检不执行它，也不修改维护库 `postgres`。

管理身份还须持有 `pg_signal_backend` 成员权（PostgreSQL 16+ 须具备可继承的 `USAGE`；PostgreSQL 15 及更早版本在使用 `NOINHERIT` 时检查 `MEMBER`，向后端发信号前需先执行 `SET ROLE pg_signal_backend`）。缺少可用的 `pg_signal_backend` 权限、迁库角色仅靠继承获得 `CONNECT`，或将受管角色授予受管集合与指定管理身份之外的任何角色（包括无关库 B 中使用的登录角色），都会在写入前中止。在 PostgreSQL 16+ 上，若曾由其他 `CREATEROLE` 角色创建受管角色，请收回其遗留的创建者授权或通过指定管理身份重建该角色；请由数据库管理员分离登录并核对直接授权后重试。

### 导出和还原预检

即使是 `storage-only` 也要提供 `database.external_admin_url`。可选 `database.external_export_url` 指定只读导出身份。执行 `REVOKE CONNECT` 前，每个已存在的受管库（范围包括启用的 `views`）会在单个 `BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY` 事务内完成导出端 schema、表、锁与 RLS 检查并随即回滚（`ROLLBACK`；显式指定 `READ COMMITTED` 可覆盖诸如 `REPEATABLE READ` 等更严格的会话默认隔离级别，确保加锁后复读能观测到并发提交的 DDL）：核验所有非系统 schema 的 `USAGE`（其中必须包含 `public`）、每张表、分区表和物化视图的 `SELECT`、对所有受管表和分区表执行 `ACCESS SHARE`（`NOWAIT`）`LOCK TABLE`、对已填充物化视图执行 `SELECT ... LIMIT 0`（该语句本身获取 `AccessShareLock`，并受 `lock_timeout='2s'` 约束）、对未填充物化视图执行 `pg_catalog.pg_relation_size(c.oid)`（在不扫描数据行的前提下获取受 `lock_timeout='2s'` 约束的 `AccessShareLock`）、加锁后的 OID、填充状态（`c.relispopulated`）、权限与 RLS 一致性复核，并与管理身份目录前像核对 schema 及合格关系（`r`/`p`/`m`，排除非表与物化视图的其余关系类型）身份完全一致（同时保留存在 schema 但零合格表的合法场景）。PostgreSQL 拒绝对物化视图执行 `LOCK TABLE`，也拒绝对未填充物化视图执行 `SELECT ... LIMIT 0`，因此通过 `pg_relation_size` 探测未填充物化视图并在加锁前后快照中对比 `c.relispopulated`，可验证其可加锁性并拒绝并发填充漂移。RLS 表要求 `BYPASSRLS`，或由未强制 RLS 的精确表属主（`c.relowner = r.oid`，不依赖继承角色权限）导出。禁止使用 `--enable-row-security`（含 `--enable-row-sec` 等缩写形式），否则可能漏行（`precheck(..., dump_args=...)` 会校验传入的 `dump_args`，而 `pg_dump` 调用本身及运行时的 `--enable-row-security` 强制拦截接线仍归属 `DL-105`）。之后再执行独立的还原与序列探测。

导出事务回滚后，独立只读查询逐库核验还原授权与序列访问权限：管理身份核验库级 `CREATE`（即 PostgreSQL 在重放 `ALTER SCHEMA ... OWNER TO` 时对当前执行角色的要求，因此 schema 属主自身无需库级 `CREATE`）、对象属主覆盖授权（PostgreSQL 16+ 须具备 `SET` 成员权，PostgreSQL 16 以下须具备 `MEMBER` 成员权，覆盖库属主以及含空 schema 在内的所有非系统 schema、非扩展成员关系 `pg_class`［含复合类型底层关系］、例程 `pg_proc`、独立非数组类型 `pg_type`［`typrelid = 0`］、外部数据包装器 `pg_foreign_data_wrapper`、外部服务器 `pg_foreign_server`［对每个非扩展成员服务器，管理身份与目标 `srvowner` 还须通过 `srvfdw` 对所引用的外部数据包装器具备有效 `USAGE`，包括默认 `fdwacl` 为 NULL 的扩展属主包装器如 `postgres_fdw`］、事件触发器 `pg_event_trigger`、发布 `pg_publication`［且非扩展成员发布的属主还须对当前数据库具备有效 `CREATE` 权限］、非内置/非扩展语言 `pg_language`［`oid >= 16384`］以及非系统 schema 中的扩展统计 `pg_statistic_ext`、排序规则 `pg_collation`、编码转换 `pg_conversion`、操作符 `pg_operator`、操作符类 `pg_opclass`、操作符族 `pg_opfamily` 与文本搜索配置/词典 `pg_ts_config`/`pg_ts_dict` 属主；对于包含受检对象的已填充非系统 schema，管理身份自身须具备所在 schema 的 `USAGE` 与 `CREATE`，且各受检对象属主须具备所在 schema 的 `CREATE`）、ACL 还原授权（对于任何带有非 NULL ACL 的对象——`pg_database`、非系统 `pg_namespace`、`pg_class`、未删除的普通列 `pg_attribute.attacl`、非系统 `pg_proc`、独立/复合非数组 `pg_type`［`typrelid = 0` 或关联 `pg_class.relkind = 'c'`，排除普通关系行类型与伴生数组类型］、`pg_foreign_data_wrapper.fdwacl`、`pg_foreign_server.srvacl` 或 `pg_language.lanacl`，以及任何库级 `defaclnamespace = 0` 或非系统 schema 的 `pg_default_acl` 默认权限条目 `defaclrole`——管理身份均须具备对应对象属主或 `defaclrole` 的 `USAGE` 成员权，对任何限 schema 对象（`pg_class`、`pg_attribute`、`pg_proc`、`pg_type`，含扩展成员）或限 schema 默认权限还须具备所在 schema 的 `USAGE`，且其中任意 `aclitem` 的授权者既非 `current_user` 又非该属主/`defaclrole` 时直接拒绝，因为 `pg_dump`/`pg_restore` 会通过仅超级用户可执行的 `SET SESSION AUTHORIZATION` 重放委托授权）以及不存在 PostgreSQL 大对象（不支持 `pg_largeobject_metadata`，若存在任何大对象将直接拒绝）；同时导出身份核验每个非系统序列的 `USAGE` 与 `SELECT`。由于 `admin -> managed` 采用 `ADMIN OPTION` 且关闭继承（`INHERIT FALSE`，具备 `SET`/`MEMBER` 而无 `USAGE`；PostgreSQL 16+ 须保留默认 `SET` 成员选项，否则 `RESTORE` 对象属主检查无法通过），导出身份无法在受管角色拥有的序列上持有 `USAGE` 而不触发不可重放的非 NULL ACL（`relacl` 授权者校验）。在 PostgreSQL 16+ 上，逐条成员授权选项允许管理身份对 `$managed_roles` 保持 `ADMIN OPTION` 且 `INHERIT FALSE`，同时对独立的非受管属主角色（例如 `mega2_migrator` 或指定属主角色）持有 `SET` + `USAGE` 成员权，由该角色拥有全部表、`SERIAL`/identity 序列、例程、类型以及任何带有非 NULL ACL 或 `pg_default_acl` 条目的对象，并对专用导出角色授予所有非系统序列的 `USAGE, SELECT` 权限。但在 PostgreSQL 15 上，`INHERIT` / `NOINHERIT` 属于角色级属性，统一作用于所有直接成员关系而非逐条授权的 `WITH INHERIT`，且 SQL 中的 `MEMBER` 回退仅能满足不带非 NULL ACL 对象的属主检查：`NOINHERIT` 管理身份无法对其他角色持有 `USAGE`，而 `INHERIT` 管理身份则会触发 `admin -> managed` 非继承校验拒绝。因此，PostgreSQL 15 上可落地的配置须由管理身份（`database.external_admin_url`）自身直接拥有全部带有非 NULL ACL 或 `pg_default_acl` 条目的对象（实际即由管理身份直接拥有表、`SERIAL`/identity 序列、例程与类型），并向专用导出角色授予所有非系统序列的 `USAGE, SELECT` 权限。扩展成员对象（`pg_depend.deptype = 'e'`，如 `pg_trgm` 函数）不纳入属主检查，因为 `pg_dump` 不为其生成 `ALTER ... OWNER TO`；但扩展成员上的任何非 NULL ACL（不仅限自定义 ACL）在管理身份对对象属主缺少 `USAGE` 或存在委托授权者时仍会直接拒绝——包括由 `scripts/traces_pg_trgm_bootstrap.sh --apply` 对超级用户拥有的扩展成员施加的 `EXECUTE` 授权，因为非超级用户管理身份 `admin` 无法持有初始超级用户的 `USAGE`。在 PostgreSQL 14 及更早版本上，默认 `public` schema 由初始超级用户拥有，除非变更属主（或升级至 PostgreSQL 15+），否则无法通过非超级用户属主/ACL 还原预检。全部导出与还原批次完成后，管理身份连接会在 `pg_database` 复核受管数据库列表（包括确认记入 `absent_dbs` 的库仍不存在）。遇到 `BACKUP_CONSISTENCY_UNPROVABLE` 请排查缺权、大对象或快照漂移。此外在逐库检查前后，管理身份分别在 `postgres` 上查询 `pg_prepared_xacts WHERE database = ANY($managed_dbs)`（绑定完整受管库列表，包含记入 `absent_dbs` 的库）；若受管库存在未决事务，则返回 `EXTERNAL_PG_PREPARED_XACTS_PRESENT`，请先向事务协调者确认结果再重试。无关库 B 中的未决事务不影响预检通过。

### 2.1 评估栈（本机试用，推荐入口）

评估栈按平台提供两个变体；两者都从 **Docker Hub 拉取正式发布镜像** `genedna/mega2:latest`（`pull_policy: always`），不构建源码。组件：mega2 + Postgres + Redis + RustFS + `rustfs-init`（自动建 `mega2` 桶）；mega2 在服务启动时自动初始化空 Monorepo，**不需要** `service init` bootstrap。

- [`macos-orbstack-storage-only-compose.yml`](../macos-orbstack-storage-only-compose.yml)——macOS + OrbStack。利用 OrbStack 的 `*.orb.local` DNS，让 RustFS endpoint（`http://mega2-rustfs.orb.local:9000`）在宿主机与容器内都能解析。
- [`linux-storage-only-compose.yml`](../linux-storage-only-compose.yml)——Linux Docker。把 Postgres/Redis/RustFS 发布到宿主机回环，并让 mega2 以 `network_mode: host` 运行，使 `http://127.0.0.1:29000` 对两侧都可达。

之所以分两个变体，是因为 artifact **预签名 URL** 的 host 参与 SigV4 签名：同一个地址必须同时服务 mega2 进程（SDK + 签名）与宿主机客户端（直连下载 blob），而两个平台提供这一共享名称的机制不同。

两个文件都自成一体：只引用镜像与具名卷，没有源码构建或绑定挂载，所以不需要检出本仓库——从 gitmega.ai 下载同名文件，在任意目录即可启动。

```bash
# 按平台下载（无需检出本仓库），之后在同一目录运行 docker compose
curl -fsSLO https://gitmega.ai/macos-orbstack-storage-only-compose.yml   # macOS + OrbStack
curl -fsSLO https://gitmega.ai/linux-storage-only-compose.yml            # Linux Docker
docker compose -f <文件> up -d --wait
docker compose -f <文件> logs -f mega2
docker compose -f <文件> down      # 具名卷保留数据；down -v 清空
```

两个栈都是**仅限本机的匿名设置**：`push_auth=none`、匿名读写，HTTP 只绑定 `127.0.0.1:9000`。不要绑定 `0.0.0.0` 或经反向代理暴露；共享 / 公网部署用下面的 token 栈或自建编排。端到端操作演示见 [`quick-start.zh.md`](./quick-start.zh.md)。

完整的 mega2 + [MegaUI](https://github.com/gitmono-dev/megaui) 工作区改用 [`macos-orbstack-megaui-compose.yml`](../macos-orbstack-megaui-compose.yml) 或 [`linux-megaui-compose.yml`](../linux-megaui-compose.yml)。原 storage-only 文件保持不变；新文件将 mega2 运行在 `review` 模式（`config-review.toml`，启用 Change List），增加 `megaui-next`、`megaui-collab` 与 `website-db-init`，并在共享 PostgreSQL 实例上分别创建 `mega2` 和 `megaui` 数据库。两种栈都以 `pull_policy: always` 从 Docker Hub 拉取发布镜像：mega2 默认使用 `genedna/mega2:latest`，MegaUI 使用 `genedna/megaui:latest`、`genedna/megaui-db-init:latest` 与 `genedna/megaui-collab:latest`。在 mega2 仓库根目录运行 `docker compose -f <文件> up -d --wait`。Web 地址为 `http://127.0.0.1:7001/en/signin`，mega2 API 为 `http://127.0.0.1:9000`，协作服务为 `http://127.0.0.1:7002`。

**双仓协同发布：** mega2 与 MegaUI 必须发布同一稳定版本。两个仓库都要存在同名 tag，且最新 `main` CI 均为 `success`；任一仓库缺少同名 tag、CI 运行中或失败时，`.github/workflows/docker.yml` 会阻止镜像发布。同一个 tag（含次版本通道与 `latest`）会发布到 `genedna/mega2`、`genedna/megaui`、`genedna/megaui-db-init` 与 `genedna/megaui-collab`。

### 2.2 源码构建的测试 / 实验栈：`docker/docker-compose-storage-only.yml`

[`docker/docker-compose-storage-only.yml`](../docker/docker-compose-storage-only.yml) 是从源码**构建**镜像的本地 / 实验室参考栈（用于部署演练与 smoke，不是正式分发形态）：mega2 + Postgres + Redis + RustFS，挂载 [`config/config-storage-only.toml`](../config/config-storage-only.toml)。与 IT 栈 `docker/docker-compose.test.yml` 可并存（端口不冲突）。

服务与宿主端口（以 compose 文件为准）：

| 服务 | 容器端口 | 宿主发布 | 说明 |
| --- | --- | --- | --- |
| mega2 HTTP | 8000 | `127.0.0.1:9000` | Git smart HTTP + LFS + storage-only API + Swagger UI |
| mega2 SSH | 2222 | `127.0.0.1:2222` | 仅 upload-pack（receive-pack 由配置关闭） |
| postgres | 5432 | `127.0.0.1:25432` | |
| redis | 6379 | `127.0.0.1:26379` | |
| rustfs API | 9000 | `127.0.0.1:29000` | 默认 S3 兼容对象存储 |
| rustfs console | 9001 | `127.0.0.1:29001` | |
| git-smoke | — | 不发布端口 | `--profile smoke` 黑盒冒烟（见 [`deploy-trunk.md`](./deploy-trunk.md) §8.1） |

首次启动与 bootstrap：

```bash
# 首次构建（context = 仓库根）
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml build mega2

# 启动（默认 RustFS，不要加 --env-file）
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml up -d --wait

# 空卷 bootstrap（一次性；创建初始图，不起监听）
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml exec -T mega2 \
  mega2 --config /etc/mega2/config.toml service init --yes
```

**Push token secret**：compose 把 token 文件挂载为 `/run/secrets/mega2-push-token`，默认源 `./secrets/mega2-push-token.local`（`secrets/` 已 gitignore，需自行创建）。生产部署用 `MEGA2_PUSH_TOKEN_FILE=/path/to/secret` 指向真实 secret 文件，勿提交明文。token 配置与 `paths` 授权语义见 [`deploy-trunk.md`](./deploy-trunk.md) §3。

### 2.2.1 `push_auth=none` 覆盖变体

[`docker/docker-compose-storage-only.auth-none.yml`](../docker/docker-compose-storage-only.auth-none.yml) 是 opt-in 覆盖：与基础文件双 `-f` 组合，把 mega2 的配置重挂载为 `config/config-storage-only.none.toml`，并 `--force-recreate mega2`：

```bash
docker compose -p mega2-trunk \
  -f docker/docker-compose-storage-only.yml \
  -f docker/docker-compose-storage-only.auth-none.yml \
  up -d --wait --force-recreate mega2
```

> **警告**：`push_auth=none` 等于匿名 receive-pack **以及匿名 LFS 上传**，只适用于受控内网、回环或 Unix socket 前置的部署。绝不暴露到公网。切回 token：去掉第二个 `-f`，再 `--force-recreate mega2`。

### 2.2.2 对象存储切换

默认后端是 RustFS（`s3compatible`），直接 `up` 即可。仅当把 mega2 改成本地文件系统后端时加 `--env-file`（RustFS 容器仍会启动，只切 mega2 的 `storage_type`）：

```bash
docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml \
  --env-file config/compose.env.storage-only.local up -d --wait
```

env 文件内容见 [`config/compose.env.storage-only.local`](../config/compose.env.storage-only.local)；后端契约见 [`refactoring/orbit.md`](./refactoring/orbit.md)。

## 3. 二进制 / 容器部署

不想从源码构建时，可以直接用 Docker Hub 上的正式发布镜像 `genedna/mega2:latest`（评估栈 compose 文件拉取的就是它）。自行构建二进制：

```bash
cargo build --release -p mega2   # 产物 target/release/mega2
```

[`Dockerfile`](../Dockerfile) 是同一产物的容器化：双阶段（`rust:1.97-bookworm` builder → `debian:bookworm-slim` runtime），配置拷入 `/etc/mega2/config.toml`，`MEGA_BASE_DIR=/var/lib/mega2`，`EXPOSE 8000`，`ENTRYPOINT` 为 mega2，默认 `CMD` 为 `service http --host 0.0.0.0 -p 8000`。

按需要选择 service 形态（CLI 全貌见 `src/commands/mod.rs` 与 [`AGENTS.md`](../AGENTS.md)）：

- `service http --host 0.0.0.0 -p 8000` — 仅 HTTP（Dockerfile 默认）。
- `service ssh` — 仅 SSH（upload-pack）。
- `service multi http ssh -p 8000 --ssh-port 2222` — 单进程同时起 HTTP + SSH（compose 栈用法）。

进程管理：mega2 是单一长驻进程，用 systemd 或容器 restart policy 管理即可；状态全部在外部依赖（Postgres / Redis / 对象存储）与 `MEGA_BASE_DIR` 数据目录。配置热重载为 5s 轮询 watcher，只有白名单字段即时生效，其余字段报 `restart_required`（见 [`src/config/reload.rs`](../src/config/reload.rs)）——改配置后留意日志，需要时重启进程。

## 4. 外部依赖与最低要求

| 依赖 | 说明 |
| --- | --- |
| PostgreSQL | 必需。compose 栈用 18.x。traces 搜索所需的扩展初始化、bootstrap 脚本与索引恢复见表后的「PostgreSQL 说明」。 |
| Redis | 必需。compose 栈用 8.x。 |
| 对象存储 | 必需，三选一：本地文件系统（`storage_type="local"`，仅单节点）、S3 兼容（默认，RustFS / MinIO / 云 S3）、GCS。经 [`refactoring/orbit.md`](./refactoring/orbit.md) 的 `build_object_storage` 构建。 |
| Vault | 无外部服务：内嵌 Vault 来自 crates.io `libvault` + [`src/contract/vault/`](../src/contract/vault/)，见 [`refactoring/vault.md`](./refactoring/vault.md)。 |

**PostgreSQL 说明：**

- **扩展初始化：**全新 storage-only 库会执行 [`docker/traces_pg_trgm_init.sql`](../docker/traces_pg_trgm_init.sql)，在 NOLOGIN 角色 `mega2_traces_ext_owner` 拥有的 schema `mega2_extensions` 中安装 `pg_trgm` 1.6。已有 volume 不会重跑这段 init。[`docker-compose-storage-only.auth-none.yml`](../docker/docker-compose-storage-only.auth-none.yml) 不替换 Postgres 服务，因此保留这份 init 挂载。
- **bootstrap 脚本：**把 `MEGA2_TRACES_PG_ADMIN_URL` 指到目标库，把 `MEGA2_TRACES_PG_APP_ROLE` 设为应用角色，再运行 `scripts/traces_pg_trgm_bootstrap.sh --check` 或 `--apply`。`--apply` 授予该角色 schema 的 `USAGE` 和其中函数的 `EXECUTE`，不授予 `CREATE` 或所有权。若 `pg_trgm` 已装在其它 schema，脚本以 `wrong_namespace` 停止，不移动也不删除它。views 库 `mega2_hp25_views` 是独立数据库：把管理员 URL 指到该库后运行同一脚本。
- **搜索索引：**trace fragment 的 GIN 索引由启动后的后台任务创建，不在普通迁移里建：扩展缺失、namespace 不符或角色无建索引权限时，搜索保持不可用，但不影响普通启动和 traces Git 发布。operator 补齐扩展配置后，同一运行中的服务会在下一次 60 秒检查时采纳合格的 catalog，无需重启。
- **受控恢复：**把 `MEGA2_TRACES_PG_ADMIN_URL` 指到目标库，先运行 `mega2 --config "$MEGA2_TRACES_CONFIG" traces search-index --action inspect --descriptor-file "$MEGA2_TRACES_GIN_DESCRIPTOR"`，再运行 `--action repair --execution-timeout 1800`（允许 60..7200 秒）。`repair` 只处理索引缺失或确切自有的 invalid 索引，未知或定义不符的对象不会被 DROP。

资源规格随仓库规模与推送并发而定；写路径全局串行（MonoWriteQueue），读路径水平伸缩受 Postgres / 对象存储限制。部署前用 `mega2 --config <path> config validate`（可加 `--show-sources` / `--deny-warnings`）验证配置，见 [`refactoring/config.md`](./refactoring/config.md)。

## 5. 生产加固清单

- [ ] `push_auth = "token"`，`[[git.push_tokens]]` 用 `paths` 按组件边界收窄到最小范围；**绝不**把 `push_auth=none` 暴露到公网（见 §2.1 警告与 [`deploy-trunk.md`](./deploy-trunk.md) §3）。
- [ ] 凭据经 `${file:...}` 文件挂载或 Vault SecretRef 注入；提交的 `config.toml` 不含明文（样例见 [`config/config.toml`](../config/config.toml)）。
- [ ] 反向代理终止 TLS；`MEGA_HTTP__PUBLIC_BASE_URL` 与 LFS URL 指向外部 https 地址（HTTP 明文 registry 需客户端配 insecure registry，见 [`refactoring/oci.md`](./refactoring/oci.md)）。
- [ ] `log.print_std = false`，日志落盘到 `mega_cache()/logs`；compose 栈的 `print_std=true` 仅适合容器场景。
- [ ] 宿主端口绑定回环 / 内网地址，按需放行。
- [ ] `cedar.enforcement` 保持 `off`（trunk 形态的启动前置，见 [`deploy-trunk.md`](./deploy-trunk.md) §1）。
- [ ] OCI `/v2` 按需显式开启（缺省不挂载）。旧 `[agent_capture]` 配置节会在启动时被拒绝，需从旧配置中删除。
- [ ] `[traces].enabled` 保持 false，直到操作者写入持久的 `server_id` UUID。进程不会生成这个 id。配置重载和新进程都保留它。轮换 TLS 证书或凭据不会替换它。
- [ ] 备份三件套：Postgres dump、对象存储 bucket、`mega2 --config <path> config vault backup <destination>`（Vault core key；恢复用 `config vault restore`，见 [`src/commands/config.rs`](../src/commands/config.rs)）。

**HTTP traces 准入：**HTTP traces 每进程分别允许一个接收请求和一个 fetch；过载返回可重试的 503。接收请求取消后，实际解码 worker 退出之前仍占用接收许可。

**内存与磁盘：**为进程至少预留 4 GiB 可用内存，并用最大允许推送的实测 RSS 核定部署容量；该预留值不等于生产环境已经通过资格验收。为 `TMPDIR` 配置专用可写磁盘，按完整历史对象字节及约每对象 4–5 个 inode 预留空间并监控剩余量。

**fetch 成本：**fetch 不以固定历史大小或 300 秒截断；完整 tip 闭包读取、同步压缩、文件 IO 和清理仍可能占用运行时。尚未发送 `done` 的每轮 fetch 协商也会读取并暂存完整 tip 闭包以验证 want 的可达性，随后返回 NAK；已有历史的客户端可能多次产生该成本。

**数据库等待：**发布事务的既有锁等待或 rollback 卡住时，单个接收许可可能持续被占用，其余推送均返回 503；监测数据库锁与活动事务，排查占用后再恢复流量。容量限制不会自动解决该数据库等待。

固定协议限制和对象存储条件创建资格见 [traces 协议](./refactoring/traces.md)。

## 6. 升级与形态切换

- 升级：替换镜像 / 二进制并重启。标注 `restart_required` 的配置变更必须重启才生效。
- 形态切换（`review ↔ trunk`）的启动前置（无 open CL、排空 `push_queue`、显式 `push_auth`）与索引水位重置，运维事实源是 [`deploy-trunk.md`](./deploy-trunk.md) §5，设计论证见 [`refactoring/trunk-push.md`](./refactoring/trunk-push.md)。

## 7. 可观测性

- 健康检查：`GET /api/v1/status`；compose healthcheck 用 `GET /api/openapi.json`。
- 日志：`mega_cache()/logs` 下的小时滚动文件（`log.print_std=true` 时走 stdout，compose 栈即如此）。
- API 目录：Swagger UI `/swagger-ui`、OpenAPI JSON `/api/openapi.json`。
- 栈级冒烟：`scripts/git_protocol_smoke_storage_only.sh`（Git 协议）与 `scripts/api_write_smoke_storage_only.sh`（API 写 → Git 可见性），用法见 [`deploy-trunk.md`](./deploy-trunk.md) §8.1；OCI 冒烟 `scripts/oci_smoke_storage_only.sh`（[`deploy-trunk.md`](./deploy-trunk.md) §10.2）。

## 8. 相关文档

- 使用与开发指南：[`quick-start.zh.md`](./quick-start.zh.md) · [`recipes.zh.md`](./recipes.zh.md) · [`user-guide.zh.md`](./user-guide.zh.md) · [`configuration.zh.md`](./configuration.zh.md) · [`architecture.zh.md`](./architecture.zh.md) · [`contributing.zh.md`](./contributing.zh.md)
- [`deploy-trunk.md`](./deploy-trunk.md) — trunk / storage-only 运维事实源（鉴权、SSH、LFS、形态切换、OCI、smoke）。
- [`test/install-integration-test.zh.md`](./test/install-integration-test.zh.md) — 基于 `deploy-local.sh` 的 Mega2 与 MegaUI 安装及全功能集成测试指南。
- [`user-guide.zh.md`](./user-guide.zh.md) — 仓库路径、分支和 Tag 规则，以及推送流程。
- [`development.md`](./development.md) — 本地开发与测试。
- [`config/config.toml`](../config/config.toml) + [`refactoring/config.md`](./refactoring/config.md) — 配置键与加载 / 校验语义。
- [`refactoring/orbit.md`](./refactoring/orbit.md)、[`refactoring/vault.md`](./refactoring/vault.md)、[`refactoring/oci.md`](./refactoring/oci.md)、[`refactoring/agent-capture.md`](./refactoring/agent-capture.md) — 各子系统契约。

### 旧 Capture 角色准备

激活旧 writer fence 前，部署 DBA 在维护连接上执行角色准备：旧 app role 必须是普通角色（无 SUPERUSER、BYPASSRLS、CREATEROLE）且与 maintenance role 不同，12 张旧表与 `trace_legacy_write_fence()` 的 ownership 转交 maintenance role，并证明旧 app role 不能 ALTER 这些表或禁用其 trigger。

DML 撤销与 fence 激活仍是独立步骤：撤销会移除旧 app role 与 PUBLIC 在 12 张表上的 INSERT/UPDATE/DELETE，继承授权会显式失败，并在无 active fence 时以真实拒绝写入证明结果。

旧 Capture 清除的 inventory 步骤只枚举冻结 manifest 中的前缀，并为每个对象写入一条 journal item；它要求该 journal 的 active writer fence，且不会执行数据库迁移；云 backend 必须先证明其原生版本清单能力才能通过。

## 9. 安装器选项 Schema 与只读配置导出（DL-04）

`scripts/deploy_local/py/options_schema.py` 是安装器选项的唯一声明式事实源。每个点分键
（`ui.lang`、`compose.*`、`deployment.*`、`images.*`、`paths.*`、`ports.*`、
`access.*`、`features.*`、`oci.*`、`ssh.*`、`test.*`、`megaui.*`、`ai.*`、
`gateway.*`、`runtime.*`、`database.*`、`feishu.*`、`secrets.*`）都声明类型、默认值、环境变量映射、
派生规则、校验元数据、`secret` 与 `persist` 标记以及 `aliases` 列表。全局布尔项
`deployment.accept_image_drift` 预登记 `--accept-image-drift` 命令行拼写，供后继卡直接
解析而无需改动 Schema。`deployment.accept_image_drift`、`deployment.non_interactive`、
`deployment.dry_run` 与 `deployment.confirm_wipe` 均为单次运行标志（`persist=false`），
绝不会从持久化状态重载。

每个标量都有 `value_states` 标签：`unset`、`explicit`、`explicit-empty` 或 `auto`。
仅 `persist=true` 键的 `explicit` 与 `explicit-empty` 值会写入保存状态；自动派生的 URL 与
路径绝不固化进保存 JSON，每次加载都会重新计算。`paths.*` 覆盖共享数据根目录、各服务
bind 目录与 `paths.secrets_dir`；后者在未被显式覆盖时解析为 `$DEPLOY_DIR/secrets/$PROJECT`。
执行 `config show` / `--print-config` 时，`deployment.deploy_dir` 会基于 `HOME`/当前工作
目录展开 `~` 与相对路径（默认 `$HOME/.mega2`），`compose.base_url` 会随 `compose.ref` 自动
派生；大多数 `MEGA2_*` 空字符串变量按 `${VAR:-}` 回退默认值，而六项 `${VAR+x}` 变量
（`MEGA2_RUSTFS_DIR`、`MEGA2_POSTGRES_DIR`、`MEGA2_REDIS_DIR`、`MEGA2_MEGA2_DATA_DIR`、
`MEGA2_TEST_PASSWORD`、`MEGA2_TEST_SSH_PUBKEY`）会保留显式空值为 `explicit-empty`
（其中四个服务目录显式置空时即便设置了 `MEGA2_DATA_DIR` 也回退为托管 Docker 卷）。

检查输出为每个标量报告 `provenance` 标签。六层优先级为
`Schema 默认值 < saved 手填状态 < --config < MEGA2_* 环境变量 < CLI 标志/--set/--secret-* < TUI 编辑`；
胜出标签为 `default`、`saved`、`config`、`env`、`secret-file`、`secret-fd`、`cli` 与 `tui`，
三个 CLI/秘密输入同属一个优先级层。

```bash
./deploy-local.sh config defaults
./deploy-local.sh --dump-defaults       # 与 config defaults 逐字节一致
./deploy-local.sh config show
./deploy-local.sh --print-config        # 与 config show 相同的文档
```

`config defaults` 输出 JSON Schema；`config show` 输出确定性 JSON，包含 `values`、
`provenance`、`value_states` 与解析后的 `paths` 对象。两个命令均为只读操作，不写入任何
状态文件，也不打开交互终端。

## 10. 严格 CLI 分发、生命周期门控与兼容环境变量别名（DL-42）

安装器 CLI 只接受已注册的命令与参数。未注册子命令与未知参数会在任何部署状态落盘、
交互向导、Docker、数据库或存储操作之前以非零状态立即退出（具备 `python3` 时 CLI 分发会使用
并清理私有临时运行目录，缺少 `python3` 时则在解压前直接阻断）；未知参数与未注册的 `config` 动作（如裸 `config`、
`config unknown` 或 `config frobnicate`，与 `DL-04` 只读配置导出契约保持一致）返回
`UNKNOWN_ARGUMENT`，未知顶层或生命周期子命令（例如 `not-a-command`、裸 `migrate`、
`migrate frobnicate`、`backup frobnicate`、`update frobnicate` 或裸 `test`）返回
`UNKNOWN_SUBCOMMAND`。生命周期路由在任何门控评估之前先校验参数：诸如
`migrate frobnicate`、裸 `migrate`、`migrate --bogus`、`backup --bogus`，
或取值选项紧跟另一个 `--flag`/空内联值等非法调用一律以结构化错误码与退出码 2 拒绝。
`--accept-image-drift` 需配合 `--print-config` 或 `config show` 等已注册非生命周期出口使用，
并以 `cli` 来源设置 `deployment.accept_image_drift`（重复或孤立传入以退出码 2 阻断）。
`--print-config` 与 `config show` 将全部 `secret=True` 值替换为 `"<redacted>"`，包括经环境变量
`MEGA2_TEST_PASSWORD` 继承的口令。不传新的自动化参数时，传统交互向导与位置式模式
（`megaui`、`MegaUI`、`MEGAUI`、`storage`、`storage-only`、`STORAGE`、`STORAGE-ONLY`，
支持前后 ASCII 空格/制表符空白以及空参数 `""`）、Compose 文件（不含控制字符的 `.yml`/`.yaml`）和
带有效主机的 HTTP(S) URL（含合法国际化域名 IDN，进入向导前自动规范化大小写 `http://`/`https://` 协议头）
保持 100% 兼容；缺少主机、畸形 IPv6 方括号、含空白/控制字符、空端口或非法端口（如 `[::1]:` 或 `host:`，
即便以 `.yml`/`.yaml` 结尾）的畸形 HTTP(S) URL 以及分离式（`--flag val`）或内联（`--flag=val`）为空/`-` 开头的
非法参数值均以退出码 2 失败阻断。非向导路由与 HTTP(S) URL 校验均依赖 `python3`；当 `PATH` 中缺少
`python3` 时，将在解压、校验或访问终端前直接以退出码 2 和错误码 `MISSING_PREREQUISITE` 失败阻断。

十三个生命周期门控集中登记，严格遵循计划交付顺序
（`DL-128 -> DL-131 -> DL-115 -> DL-136 -> DL-32 -> DL-77 -> DL-93 -> DL-114 -> DL-94 -> DL-95 -> DL-112 -> DL-154`），
在指定闭环交付之前以退出码 78 拒绝执行（已解锁但尚无处理函数的路由返回 `ROUTE_HANDLER_NOT_REGISTERED`）。
单元测试可注入隔离的交付卡号或显式闭环集合（显式传入 `stage=` 时与未来 `DELIVERED_CLOSURES` 隔离，确保
初始全闭锁断言长期有效），发布集成（`stage=None`）则按已交付闭环动态判断。

| 闭锁路由 | 机器错误码 | 解锁卡 |
| --- | --- | --- |
| `test --mode=reversible-write` | `REVERSIBLE_WRITE_NOT_YET_ENABLED` | DL-128 |
| `backup` | `BACKUP_NOT_YET_ENABLED` | DL-131 |
| `backup verify`、`--trial-restore` | `BACKUP_VERIFY_NOT_YET_ENABLED` | DL-115 |
| `restore --confirm-destroy` | `RESTORE_NOT_YET_ENABLED` | DL-136 |
| `update --check` | `UPDATE_CHECK_NOT_YET_ENABLED` | DL-32 |
| `update` | `UPDATE_NOT_YET_ENABLED` | DL-77 |
| `migrate unfreeze` | `MIGRATE_UNFREEZE_NOT_YET_ENABLED` | DL-93 |
| `migrate export --intent=drill` | `MIGRATE_EXPORT_NOT_YET_ENABLED` | DL-114 |
| `migrate unfreeze --revoke-receipt` | `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED` | DL-94 |
| `migrate import --intent=drill`、`migrate drill-cleanup` | `MIGRATE_DRILL_NOT_YET_ENABLED` | DL-95 |
| `migrate prepare-target` | `MIGRATE_TARGET_NOT_YET_ENABLED` | DL-112 |
| `migrate revoke-cutover` | `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED` | DL-112 |
| `migrate export --intent=cutover`、`migrate authorize-cutover`、`migrate import --intent=cutover` | `MIGRATE_CUTOVER_NOT_YET_ENABLED` | DL-154 |

全部 19 个既有 `usage()` 环境变量继续作为受校验输入（与安装器共享 `MEGA2_TEST_USER`、`MEGA2_TEST_EMAIL`、
`MEGA2_TEST_PASSWORD`、`MEGA2_SSH_PORT` 与 `MEGA2_OCI_MAX_LAYER_SIZE` 的严格校验规则），并登记为 Schema 别名：

| 环境变量 | 规范键 |
| --- | --- |
| `MEGA2_DEPLOY_LANG` | `ui.lang` |
| `NO_COLOR` | `ui.no_color`（仅非空字符串置为 `true`，与 `-z "${NO_COLOR:-}"` 一致；空串维持默认 `false`） |
| `MEGA2_COMPOSE_REF` | `compose.ref` |
| `MEGA2_COMPOSE_BASE_URL` | `compose.base_url` |
| `MEGA2_DEPLOY_DIR` | `deployment.deploy_dir` |
| `MEGA2_DEPLOY_PULL_POLICY` | `images.pull_policy` |
| `MEGA2_DATA_DIR` | `paths.data_dir` |
| `MEGA2_RUSTFS_DIR` | `paths.rustfs_dir` |
| `MEGA2_POSTGRES_DIR` | `paths.postgres_dir` |
| `MEGA2_REDIS_DIR` | `paths.redis_dir` |
| `MEGA2_MEGA2_DATA_DIR` | `paths.mega2_data_dir` |
| `MEGA2_TEST_ACCOUNT` | `test.account` |
| `MEGA2_TEST_USER` | `test.user`（`1..64` 位 `[A-Za-z0-9._-]`，拒绝 `__anonymous__` 与 `fs_` 前缀） |
| `MEGA2_TEST_EMAIL` | `test.email`（仅针对 `test.email`：单个 <= 320 字符的小写 ASCII 邮箱，禁止域内 `..`；通用 `email` 如 `megaui.email_from` 维持既有 Schema 契约） |
| `MEGA2_TEST_PASSWORD` | `test.password`（`""` 或 8–128 个字符；秘密，全部输出脱敏） |
| `MEGA2_TEST_SSH_PUBKEY` | `test.ssh_pubkey` |
| `MEGA2_SSH_ENABLED` | `ssh.enabled` |
| `MEGA2_SSH_PORT` | `ssh.port`（严格十进制整数 `1024..65535`，拒绝首尾空白） |
| `MEGA2_OCI_MAX_LAYER_SIZE` | `oci.max_upload_chunk_bytes`（`oci.max_layer_size` 同步映射规范值、来源与状态；按精确整数缩放兼容 `1.5G`、`1 G`、`1048576B`、`01048576`、`1048576.0` 等 `1M..64G` 写法） |

未显式覆盖时，`paths.secrets_dir` 解析为 `$DEPLOY_DIR/secrets/$PROJECT`。

## 11. 外部配置与通用覆写（DL-05）

`scripts/deploy_local/py/config_loader.py` 实现非交互配置输入。`--config PATH` 接受嵌套
JSON 对象或 dotenv 文件。配置文件必须是普通文件：符号链接目标（或其祖先目录）、目录、设备与
FIFO 均以 `UNSAFE_PATH` 立即拒绝且绝不阻塞；读取上限为 1 MiB 并按 UTF-8 解码。JSON 键与值类型
均由 `options_schema.py` 校验：对已声明叶子键传入空对象 `{}` 报 `INVALID_VALUE`，
未声明命名空间 `{}` 报 `UNKNOWN_OPTION`，拒绝 `NaN`/`Infinity` 与重复/冲突键
（`INVALID_JSON`、`DUPLICATE_CONFIG_KEY`）；上述错误均在写入任何状态之前以退出码 2 退出。
dotenv 仅接受字面 `MEGA2_*` 字符串赋值（另含兼容 `NO_COLOR` 别名），允许可选 `export` 与
`#` 注释（仅行首或空格/制表符后的 `#` 作为注释起始，无引号 `longpassword#1`、`#longpassword`
与 URL 片段原样保留）。单引号内容严格按字面值读取；双引号仅允许 `\"` 与 `\\` 转义（其余反斜杠
序列一律以 `UNSAFE_DOTENV` 拒绝）。静态 Python AST 白名单逐项校验赋值：变量展开、命令替换、
shell 操作符、三引号、隐式引号拼接、重复名称、格式错误的行与异常分隔符均被拒绝，绝不通过 `source` 执行该文件。

```bash
./deploy-local.sh --config ./deploy.json --print-config
./deploy-local.sh --config ./deploy.env --set ui.lang=en --print-config
./deploy-local.sh --unset mega2.public_url --print-config
./deploy-local.sh --unset mega2.public_url
```

`--set KEY=VALUE` 创建带 `cli` 来源的 `explicit` 值（空值记为 `explicit-empty`）。任何
`secret=True` 键都在后续处理或持久化前以 `SECRET_PLAINTEXT_FORBIDDEN` 拒绝；请改用
`--secret-file`、`--secret-fd`、兼容环境变量别名或无回显 TTY 输入。`--unset KEY` 清除手填或配置覆写并在内存中重新激活 Schema 派生规则；目标持久化文件
`<deploy_dir>/deploy-state.json` 按 CLI `--set deployment.deploy_dir`、`MEGA2_DEPLOY_DIR`、
`--config` 中的 `deployment.deploy_dir` 或默认 `~/.mega2` 顺序选定（`--unset deployment.deploy_dir`
清除该选定文件中的键，而不会改写 `~/.mega2`）。`--print-config` / `config show` 只读读取
`<deploy_dir>/deploy-state.json` 而不写入磁盘，而单独传入 `--unset KEY`（不带导出动作）
会在全部参数校验通过后原子移除 `<deploy_dir>/deploy-state.json` 中最终仍为清除态的对应手填覆盖
并保留其余键。若磁盘上尚不存在 `deploy-state.json`，`HOME` 或部署目录经过符号链接不会阻塞只读导出、
校验或 `--unset`；一旦 `deploy-state.json` 已存在，则文件本身及其祖先路径均禁止符号链接且需对调用者可读（否则报
`UNSAFE_PATH`）；若部署目录不可检索（缺少 `x` 检索权限，导致 `lstat` 探测返回 `EACCES`
或其他非缺失 I/O 错误），则会在任何导出、校验或清理操作前直接以 `CONFIG_READ_FAILED`（退出码 `2`）
失败阻断，而不会误判为无持久化文件。若目录不可列举但仍具备检索权限（例如属主模式 `0100` 或 `0300`），
`lstat` 探测与只读读取仍可执行，而持久化 `--unset` 会以 `OPERATION_FAILED`（退出码 `2`）失败：
当目录不可写时（如 `0100`）在替换文件前失败且原文件不变，当原子替换完成后再以只读方式打开父目录或执行
`fsync` 失败时（如 `0300`）则更新已落盘。总体而言，写前校验错误及原子 `os.replace` 重命名前的
I/O 失败保证 `deploy-state.json` 逐字节不变；若原子重命名已提交后在打开父目录或目录 `fsync`
持久性阶段发生错误，则以退出码 2（`OPERATION_FAILED`）退出，文件已为更新后的原子态且无重命名后回滚。所有 `--set`、`--unset` 与 `--accept-image-drift` 严格按 CLI 参数顺序
生效。仅传 `--config`/`--set` 而不带 `--print-config`/`config show` 时只做校验并以 0/2 退出；
与 `--dump-defaults`/`config defaults` 混用、重复 `--config` 或混用/重复导出动作返回
`CONFLICTING_ARGUMENT`（为空/`-` 开头取值以及导出动作后多余位置参数返回 `UNKNOWN_ARGUMENT`）。
解析优先级保持
`Schema 默认值 < saved 手填状态 < --config < MEGA2_* 环境变量 < CLI 标志/--set/--unset/--secret-* < TUI 编辑`。
不传这些自动化参数时，原有交互向导与位置式 Compose/模式调用保持不变。

## 12. 带外秘密通道、非交互预检与擦除确认（DL-35）

`secret=True` 选项必须通过带外通道传入：

```bash
./deploy-local.sh --secret-file test.password=/run/secrets/mega2-test-password --print-config
./deploy-local.sh --secret-fd test.password=3 --print-config 3</run/secrets/mega2-test-password
```

`--secret-file KEY=PATH` 要求目标是当前有效用户拥有的普通文件，且不得设置任何 group/other 或
特殊权限位（掩码 `0o7077` 为 0，如 `0600` 或 `0400`，不满足时以 `INSECURE_SECRET_FILE` 拒绝），
文件本身及祖先路径均不得经过符号链接（`UNSAFE_PATH`）。打开时固定使用
`O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK`，并在读取前通过 `fstat`（`S_ISREG`）
校验类型，因此 FIFO、设备节点或目录会立即以 `INVALID_SECRET_FILE` 拒绝而绝不阻塞。
`--secret-fd KEY=FD` 从已打开的可读普通文件或管道描述符读取（允许 `0` 或 `3..2147483647`；
`1`/`2`、负数、非十进制或越界描述符、只写描述符、同一调用内重复描述符及其他描述符类型以
`INVALID_SECRET_FD` / `CONFLICTING_ARGUMENT` 拒绝）。当描述符指向普通文件（包括 `3<file` 等
Shell 重定向）时，同样强制要求当前有效用户拥有且权限掩码满足 `mode & 0o7077 == 0`（不满足时以
`INSECURE_SECRET_FILE` 拒绝）；管道描述符不适用普通文件属主/权限检查，而是通过默认 5 秒超时的
`selectors` 有界轮询支持非阻塞管道（超时报 `SECRET_FD_TIMEOUT`）。两条通道均会在解析阶段拒绝未声明键（`UNKNOWN_OPTION`）、
非秘密键（`NOT_A_SECRET_OPTION`）、空引用（`INVALID_SECRET_REFERENCE`）、超过 64 KiB 负载
（`SECRET_TOO_LARGE`）以及非法 UTF-8 / 多行 / 含控制字符的值（`INVALID_SECRET_ENCODING`，
至多剥离末尾一个 `\n` 或 `\r\n`）。秘密明文绝不出现在 `argv`、继承环境变量、错误信息、
`--print-config` 或 `config show` 输出中，其来源标记为 `secret-file` 或 `secret-fd`。

`--non-interactive` 绝不打开 `/dev/tty`。可独立判定的 CLI 覆写参数（含 `--set KEY=` 空值、
非法 `--mode`、未声明键、`--secret-file` 原始路径中的控制字符或代理码点、格式错误的
`--secret-*` 引用，以及 `wipe` 后置撤回确认或 `--unset deployment.project_name`）与 `MEGA2_*`
环境变量会在探测或打开 `deploy-state.json` 前于内存完成预校验（此类错误在拒绝前对状态文件的探测与打开次数均为 0；
外部 `--config`、`--secret-file` 与 `--secret-fd` 的 I/O 校验则在状态解析阶段执行，仍严格先于任何磁盘写入或 Docker 调用）。
完整状态与路径探测（`saved_state_exists`）在预检阶段执行一次，先于任何状态写入或 Docker 操作
（单独执行 `--unset KEY` 且修改已有 `deploy-state.json` 时，提交阶段 `unset_saved_values` 仍会按常规在写前复查是否存在并重读）；
任一失败均以退出码 `2` 阻断且零继续、零修改磁盘。
不带动作调用 `--non-interactive --mode=...` 仅执行校验并以 `0` 退出而不部署；不传该标志时，
原有交互向导行为保持不变。

`--yes` 仅应答普通确认提示，绝不授权破坏性删除（缺少 `--confirm-wipe` 时以
`WIPE_CONFIRMATION_REQUIRED`、退出码 `2` 拒绝）。清理既有 Compose 数据卷必须显式传入
`--confirm-wipe`，且若后续 CLI 覆写 `--set deployment.confirm_wipe=false` 或 `--unset
deployment.confirm_wipe` 撤回确认，同样以 `WIPE_CONFIRMATION_REQUIRED`（退出码 `2`）拒绝。
为同时保护既有 YAML 命名旧实例（`mega2-megaui-linux`、`mega2-linux`、`mega2-megaui-macos` 与
`mega2-macos`）以及统一后的逻辑项目（`mega2` 或自定义项目名），`wipe --confirm-wipe` 仍要求显式设置
`deployment.project_name`（不得仅依赖 Schema `default` 来源，须通过 `--set`、`--config` 或已保存的
`deploy-state.json` 提供；例如显式传入 `--set deployment.project_name=mega2` 允许执行），若仅存在 Schema 默认来源，
则直接以 `WIPE_PROJECT_REQUIRED`（退出码 `2`）失败阻断：

```bash
./deploy-local.sh wipe --confirm-wipe --set deployment.project_name=mega2
```

确认后，`wipe` 仅执行一次预检（即使同时传入 `--secret-fd` 也只读取一次描述符），按
`<deploy_dir>/deploy-state.json < --config < MEGA2_* 环境变量 < CLI --set/--unset` 顺序解析
`deployment.project_name` 与 `deployment.dry_run`（若部署目录不可检索，同样以
`CONFIG_READ_FAILED` 失败阻断），随后在设置 `COMPOSE_DISABLE_ENV_FILE=1` 并剥离已声明秘密环境变量别名
（忽略调用目录 `.env` 文件）的环境中，仅对受管容器与命名卷执行
`docker compose -p <project> down -v`，并复查是否仍残留带有 `com.docker.compose.project=<project>` 标签的容器或命名卷。
子进程输出统一按 UTF-8 替换解码且绝不透传原始 stdout/stderr 文本：
Docker 调用失败报 `WIPE_FAILED`（退出码 `2`，仅返回受限安全错误类别）；若 Compose 返回目标项目无受管资源，则以
`WIPE_PROJECT_NOT_FOUND`（退出码 `2`）失败退出；若 Compose 提示 `"still in use"` 或 `down -v` 后仍有项目容器/命名卷残留，则以 `WIPE_INCOMPLETE`（退出码 `2`）失败退出而不误报 `0`。若 `dry_run` 生效（经由 `--set`、
配置文件或环境变量 `DL45_DRY_RUN` 设为 `1`/`true`/`yes`/`on`），变更型 Docker 动词会在调用前以
`DRY_RUN_CONTAINER_MUTATION_FORBIDDEN`（退出码 `78`）失败阻断。受管 `wipe` 绝不会删除宿主机
bind 目录及其数据：非空宿主机 bind 内容完整留存，包括 `schema=0` 宿主机 bind 归属标记文件
`$AUTHORITY_ROOT/.mega2-scope.json` 与位于 `PGDATA` 之外的同级 `.mega2-owner-*` 文件。

## 13. 零持久化 dry-run 预览（DL-45）

```bash
./deploy-local.sh --dry-run --non-interactive --mode=storage-only
```

`--dry-run` 仅在单个由 Shell 持有、当前有效用户拥有且权限为 `0700` 的 `mktemp` 私有预览目录
（`$TMPDIR/mega2-preview.*`）内完成校验与渲染，目录内文件（`config.json` 与 `stdout.json`）权限
均为 `0600`，秘密值在预览输出中始终保持 `<redacted>` 脱敏状态。若将 `--dry-run` 与
`--set deployment.dry_run=false` 或 `--unset deployment.dry_run` 混用，会在探测状态前直接以
`CONFLICTING_ARGUMENT`（退出码 `2`）拒绝。

真实 `$DEPLOY_DIR` / `secrets/$PROJECT` 目录树及既有 `deploy-state.json` 全程保持逐字节不变
（即使与 `--unset KEY` 组合也不会写入），且绝不生成持久化密钥、清单、锁或证书文件。
若预览父目录缺失则报 `PREVIEW_PARENT_MISSING`（退出码 `2`）；若父目录属主/权限不安全，或在
首次创建预览与运行时临时目录之前由规范加载器解析所有有效 `$DEPLOY_DIR` 与已保存状态根目录
（含默认值、既有 `deploy-state.json`、JSON/dotenv `--config`、`MEGA2_DEPLOY_DIR` 与
`--set`/`--unset`，并涵盖间接触发的 `--set deployment.dry_run=true` 调用）发现其等于或位于
`$DEPLOY_DIR` 内部，则零写入直接以 `INSECURE_PREVIEW`（退出码 `2`）拒绝而不触碰 `$DEPLOY_DIR`。

Docker 守卫采用严格的只读白名单机制：先跳过已声明的全局标志（含 `-c`、`-H`、`--host`、
`--context`、`--config`、`-l`、带严格布尔值校验的 `--tls*`、`-D` 及 `-Dc`/`-DH` 等组合短标志），
仅放行已知只读命令（`version`、`info`、`ps`、`images`、`inspect`、`logs`、`volume ls`、
`image ls` 等）及管理命令组后的末尾 `--help`/`-h`；其余一切命令、别名及管理组内或全局上的
未知/畸形动词与标志（如 `rmi`、`login`、`manifest`、`node`、`checkpoint`、`compose`）
均在执行前以 `DRY_RUN_CONTAINER_MUTATION_FORBIDDEN`（退出码 `78`）失败阻断。即使已保存的
`deploy-state.json` 损坏，`wipe --confirm-wipe --dry-run` 同样在容器变更前以退出码 `78` 阻断。
只读预览渲染绝不连接 Docker daemon。

`EXIT` trap 会在正常退出或失败退出时删除整个私有预览目录树（含 Python 生成的 `config.json`）；
`SIGINT`（`130`）与 `SIGTERM`（`143`）处理器在 `mktemp -d` 分配与变量交接期间使用原子延迟信号
交接，并通过同一 `cleanup_tmp` 路径执行清理（在删除 `mega2-preview.*` 与 `deploy-local-py.*`
期间屏蔽嵌套 `INT`/`TERM` 信号）；通过 `--set deployment.dry_run=true` 触发的独立 Python
`DryRunPreview` 同样从目录创建起保持连续 `SIGINT`/`SIGTERM` 防护并在 `BaseException`、`SIGTERM`
与 `atexit` 时执行清理，确保不留下任何含秘密或预览目录残留。

## 14. 打开 secrets 之前先确定项目范围（DL-06）

在打开 `$DEPLOY_DIR/secrets/$PROJECT` 下的任何路径之前，统一通过单一路径保留规范化解析器解析
`MEGA2_DEPLOY_DIR`、已保存 `$DEPLOY_DIR/deploy-state.json` 中的 `deployment.project_name`
（与 `--print-config`、`config show`、`wipe` 保持一致）及符合 Docker Compose v2 语法的
项目名规则（`[a-z0-9][a-z0-9_-]{0,62}`，不含 `.`）。未写入 `deploy-state.json` 时允许
`$HOME` 或 `$MEGA2_DEPLOY_DIR` 为符号链接（若已通过符号链接部署目录保存 `deploy-state.json`，
预览与向导均统一以 `UNSAFE_PATH` 退出码 `2` 拒绝），而 `secrets`、`secrets/$PROJECT` 与
`.mega2-scope.json` 则严禁符号链接，且 Compose 标签、`.mega2-scope.json` 与归属标记统一记录
规范物理 `authority_root` 路径。独立 CLI `-p` 参数及非交互式安装分发属于后续安装子命令卡的范畴。

Compose YAML 的 `name`（`mega2-linux`、`mega2-megaui-linux`、`mega2-macos`、
`mega2-megaui-macos`）不是逻辑项目名；全新安装的统一默认逻辑项目为 `mega2`。通过解析
`scope-labels.yml` 或容器的 Compose 服务键识别部署形态（不受目录名、标签文本或仅改动公共
`mega2` 配置的局部覆盖文件影响），兼顾既有 `DL-06` 前升级并避免 `megaui` 与 `storage-only`
冲突：当 `deployment.project_name` 处于默认来源且对应同形态旧 YAML 名称存在既有状态（且 `mega2`
无状态或仅承载另一部署形态）时，自动沿用旧 YAML 项目名；若 `mega2` 已承载另一种形态，新的另一
种形态隔离使用对应 YAML 项目名；若两端存在形态冲突（`STACK_MODE_MISMATCH`）或未识别/同形态双份
歧义状态（`AMBIGUOUS_LEGACY_PROJECT`），均以退出码 `2` 阻断并提示在
`$DEPLOY_DIR/deploy-state.json` 中显式设置不同的 `deployment.project_name`（由于 Docker
容器与命名卷在同一守护进程内按项目名全局可见，仅更换 `MEGA2_DEPLOY_DIR` 而不更换
`deployment.project_name` 无法解除冲突）。显式项目若形态冲突则报 `STACK_MODE_MISMATCH`
（退出码 `2`），并严格隔离在 `$DEPLOY_DIR/secrets/$PROJECT` 下，绝不继承旧目录配置或绑定路径。

在清单存在之前，服务、默认网络以及具名卷 `mega2-postgres`、`mega2-redis`、
`mega2-rustfs`、`mega2-data` 注入 `com.mega2.project` 与 `com.mega2.authority_root`
（规范物理路径，对路径中的 `$` 做 `$$` 转义），并以 `0600` 持久化保存至
`$AUTHORITY_ROOT/scope-labels.yml`。升级已有具名卷时会保留原有数据与未加标签状态（若手动携带
`scope-labels.yml` 执行 `docker compose up` 请在重建提示中回答 `no`）；若默认网络因新增标签需重
建，需先解绑外部无关容器。输入中若出现禁止的预清单标签（`com.mega2.deployment_id`、
`authority_schema`、`com.mega2.authority_schema`）将直接拒绝，并在启动容器前对最终合并配置
（`final.json`）完成全量核验。

配置了宿主 bind 挂载时（以及针对任何 `$DEPLOY_DIR` / `$AUTHORITY_ROOT` 目录落点校验，即使使用
Docker 命名卷），所有预检均先于创建 `install.lock`、写入配置、破坏性清空卷（`down -v`）及创建
目录执行，并在落盘任何归属标记前对物理目录集合二次复核：包含悬空中间符号链接的路径
（`UNSAFE_PATH`）、不可创建的不存在绑定祖先（`BIND_PATH_UNCREATABLE`）、未归属目标内不可读/不可遍历
（`0111`）或超出目录遍历上限的子树（`BIND_INSPECTION_INCOMPLETE`；同项目已归属目录及 `DL-06` 前已保存
绑定目录升级允许容器私有子目录如 `PGDATA` 与大规模数据树，但仍会阻断可见嵌套归属标记）、跨部署目录与跨角色/
跨项目（含不存在与已存在的大小写、NFD Unicode 及符号链接物理别名、祖先链与下级子目录扫描）嵌套落入或反向包裹
既有绑定如 `PGDATA` 或 `$AUTHORITY_ROOT`、以及同一 `secrets` 根下无法访问的同级作用域目录或与其他项目冲突
的归属标记（`BIND_OWNERSHIP_CONFLICT`，报错指明冲突属主与标记路径以便处置；共享父目录下不可读的无关归属标记会被安全跳过，同属主重命名目录仍可沿用），
以及同项目跨角色复用/嵌套和同 `secrets` 根下跨父目录迁移绑定在 `.mega2-scope.json` 中的记录，均在碰盘前失败阻断。若仅因重新挂载或重启导致同路径设备号（`st_dev`）变化而
inode（`st_ino`）未变，仍可保留同属主连续性；若目录确已替换或从备份恢复（inode 变化），则回退严格检查并在报错中列出需手动清理的旧标记与 `.mega2-scope.json` 路径。目录的 inode、创建时间标识（`birth`）与持久卷 UUID（macOS APFS/HFS+ `vol:`、Linux `/dev/disk/by-uuid` 或 ext4/Btrfs `fsid`）可在有创建时间记录时于目录迁移后重挂继续识别属主，同时避免删除重建复用 inode 或顺序切换两块磁盘时产生误冲突（缺乏创建时间记录的旧格式，如已弃用的 128 字节 inode ext4，若复用释放后的 inode 需按报错指引清理陈旧证据）；若文件系统与运行环境同时缺少创建时间和持久卷 UUID，则仍保护同路径重挂与同设备迁移，跨父目录迁移再重挂需由原属主重新发布或清理陈旧证据。切换至不相交配置或复用旧路径期间，`.mega2-scope.json` 也会通过 `retained_binds` 继续保留无同级标记目录的路径与历史物理标识，上限为 `256` 条；达到上限后将失败阻断（`BIND_OWNERSHIP_CONFLICT`）而非静默驱逐仍可能存活的已迁移数据，同时不影响其他无关项目继续校验或写入，直至完成陈旧记录清理。当
`bind_parent` 可写时，在各绑定目录外部同父目录写入 `0600` 同级归属标记
`{bind_parent}/.mega2-owner-{role}-{sha256(realpath)[:12]}.json`，并在 `$AUTHORITY_ROOT/.mega2-scope.json`
记录 `authority_schema: 0`、`project`、`authority_root` 与 `{role, realpath, dev, ino}`；
若 `bind_parent` 不可写（如宿主根挂载点），`.mega2-scope.json` 仍会在当前 `$DEPLOY_DIR` 内正常记录该绑定，
仅跳过同级标记并输出警告（提示：缺少同级标记时无法跨独立 `MEGA2_DEPLOY_DIR` 检测归属冲突）。在 dry-run 预览模式
或未配置宿主绑定时，上述两类文件均不落盘。

在 macOS OrbStack 首次安装（`RECREATE != 1`）时，先于任何清卷或启动动作通过受界定 DNS 安全名称的专用临时探测容器
（`mega2-orb-probe-{sha256(project)[:12]}-{pid}` 探测自身 `.orb.local` 域名，复用栈内镜像
`redis:8.10.1-alpine3.23` 与 `MEGA2_DEPLOY_PULL_POLICY`）验证 DNS 解析，失败时保留退出码 `2`
（`ORB_DNS_PROBE_FAILED`），绝不误把尚未创建的 RustFS 目标容器当作前置阻断。在 macOS Compose 渲染阶段，
向导依据 `$AUTHORITY_ROOT/scope-labels.yml`（同时记录实际生效的 RustFS `container_name` 以及该项目采用默认/旧版保留还是隔离模式，因此即便旧版安装使用了恰好等于 `{project}-rustfs` 的自定义容器名，重装时仍可稳定保留自定义 URL 协议与端口）与现有容器状态持久化解析各项目的 Orb 身份，而非仅看名称选择来源：
默认项目 `mega2` 以及在不存在目标容器冲突时持有 `mega2-rustfs` 或自定义容器名的 `DL-06` 之前旧版默认安装
（`mega2-macos` / `mega2-megaui-macos`，无论自动继承还是通过 `deployment.project_name` 显式指定）均保留
`container_name: mega2-rustfs`（或用户自定义容器名）及对应 `.orb.local` 地址（MegaUI `S3_PUBLIC_URL` 保留 `/mega2` 后缀）
以确保历史对象链接持续可用；当已有统一 `mega2` 或已持有 `mega2-rustfs` 的旧版 `mega2-macos` / `mega2-megaui-macos` 并需要安装第二种部署形态时，
新增形态会自动隔离为 `{project}-rustfs`（`mega2-megaui-macos-rustfs` / `mega2-macos-rustfs`）并在后续每次重装中稳定保持；
在清卷或启动容器前，向导会按实际目标 RustFS 容器名及规范化大小写不敏感 `.orb.local` 域名
（可拦截如 `My-RustFS` 与 `my-rustfs` 的混淆冲突）校验现有 Docker 容器及各项目已落盘的 `scope-labels.yml`
占用记录（若任一 Docker 容器或卷状态查询在重试后仍失败，或同一项目同时存在多个常规 `rustfs` 容器而产生歧义，预检会以退出码 `2`、`ORB_CONTAINER_CHECK_FAILED` 中止——请先移除过期重复容器再重试——而不会把失败或歧义状态误判为不存在），仅当容器为同一 Compose 项目与 `rustfs` 服务的常规容器（非一次性 `com.docker.compose.oneoff=True` 容器）时允许复用；Compose 一次性容器（即便项目与服务标签一致）、独立无标签容器、错位服务占用或跨项目重名冲突均以退出码 `2`
（`ORB_CONTAINER_CONFLICT`）阻断（选择不同的 `deployment.project_name` 可在不改动现有数据的情况下并行共存；若是释放已停用栈的自定义容器名记录占位——例如 `mega2-macos` 上的 `my-rustfs`，其目标名不同于推断默认值 `mega2-rustfs`——或是在两个均已持有占用的旧栈间切换，只需归档或移走已停用栈的 `$DEPLOY_DIR/secrets/<project>/scope-labels.yml` 即可解除记录占位而无需删除数据或卷，但占用该目标名的残留容器仍会阻断直到移除；仅当残留状态推断出的名称与目标名一致时——例如为尚未持有占用的新项目接管标准 `mega2-rustfs`——`deploy-local.compose.yml` 等文件或遗留容器/卷才会构成占用，此时需将整个 `$DEPLOY_DIR/secrets/<project>` 移出 `$DEPLOY_DIR/secrets/`，并在确认备份好所需数据后再清理遗留的过时容器与卷；同时未接管的旧停机残余卷既不会阻塞已有项目继续使用，也不会阻塞名称不匹配的自定义目标容器名）。
非默认隔离项目会将 `rustfs.container_name` 覆写为 `{project}-rustfs`（校验无论是否开启外部网关或显式 URL，项目名在 macOS
下均不超过 56 字节，使 `{project}-rustfs` 符合 63 字节 DNS 标签上限），保持容器内部网络地址 `http://rustfs:9000`
（`rustfs-init` 及 MegaUI `MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL` / `S3_ENDPOINT`）不变，并仅针对受管 S3
环境变量（仅存储栈 `MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL`，MegaUI `MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL`
与 `S3_PUBLIC_URL`；不改写如 `AI_BASE_URL` 等非 S3 配置）将未被外部网关覆盖的 `.orb.local` 地址（含末尾根点形式
`mega2-rustfs.orb.local.`、以及被宿主机重映射端口的 `http://` / `https://` 地址）规范重写为
`http://{project}-rustfs.orb.local:9000`（保留 `/mega2` 路径）。若用户自定义 Compose 文件声明了自定义 RustFS 容器名
（如 `my-rustfs`，在默认与继承旧版重装中持续保留自定义端口与无端口 URL，仅规范化末尾根点）、采用非 S3 存储（`STORAGE_TYPE=local`、
无自定义端点的 AWS S3 或 GCS）或显式指向其他共享 `.orb.local` 域名（含末尾根点写法），原跨项目共享配置与自定义行为保持不变，
隔离的非默认项目也会将自定义容器域名一并隔离改写为 `{project}-rustfs`。无论宿主机 S3 映射端口（`ports.rustfs_api`）如何调整，受管 `.orb.local` 端点始终保持容器监听端口
`9000`，而外部 `https://` 网关域名（如 `https://example.test:10443`）维持原样不被降级。例如在同一台 macOS 上并行渲染
`team-a` 与 `team-b` 时，会分别生成互不冲突的 `team-a-rustfs` / `team-b-rustfs` 容器与
`http://team-a-rustfs.orb.local:9000` / `http://team-b-rustfs.orb.local:9000` 端点。仓库根下四份
`*-compose.yml` 模板在全周期内保持零修改。

## 15. 端口角色矩阵与 Compose `!override` 渲染（DL-25）

所有安装器端口配置项均在 `options_schema.py`（`PORT_ROLE_KEYS`、`PORT_ROLES` 及 `json_schema()["x-port-roles"]`）中以声明式注册，覆盖全部 11 个逻辑端口角色对应的 12 项 `ports.*` 配置键（以及兼容别名 `ssh.port` / `MEGA2_SSH_PORT`），合法端口范围为 `1024..65535`（`< 1`、`0`、`< 1024` 或 `> 65535` 均在写盘前以 `INVALID_VALUE`、退出码 `2` 阻断）。内部服务（`mega2` HTTP、`mega2` SSH、Web、Collab、PostgreSQL、Redis、RustFS API、RustFS Console）默认严格绑定回环 `127.0.0.1`，绝不默认暴露至 `0.0.0.0`；网关端口绑定 `access.bind_ip`（仅在 `access.scope=external` 且显式指定时对外监听，默认仍为 `127.0.0.1`）。

| 配置键 | 服务 | 宿主机默认值 | 容器端口 | 绑定接口 | 激活条件（`mode` / `scope` / `ssh`） |
|---|---|---|---|---|---|
| `ports.mega2_http` | `mega2` | `9000` | `8000`（bridge）/ 同宿主（`-p`） | `127.0.0.1` | `megaui`、`storage-only` / `local`、`external` |
| `ports.mega2_ssh` | `mega2` | `2222`（`external` 时 `12222`） | `2222`（bridge）/ 同宿主（`--ssh-port`） | `127.0.0.1` | `megaui`、`storage-only` / `local`、`external` / `ssh.enabled=true` |
| `ports.web` | `megaui-next` | `7001` | `7001`（bridge）/ 同宿主（`PORT`） | `127.0.0.1` | `megaui` / `local`、`external` |
| `ports.collab` | `megaui-collab` | `7002` | `7002`（bridge）/ 同宿主（`MEGA_COLLAB_PORT`） | `127.0.0.1` | `megaui` / `local`、`external` |
| `ports.postgres` | `postgres` | `15433` | `5432` | `127.0.0.1` | `linux` 默认激活；`macos` 显式设置时激活 |
| `ports.redis` | `redis` | `16380` | `6379` | `127.0.0.1` | `linux` 默认激活；`macos` 显式设置时激活 |
| `ports.rustfs_api` | `rustfs` | `29000` | `9000` | `127.0.0.1` | `linux` 默认激活；`macos` 显式设置时激活 |
| `ports.rustfs_console` | `rustfs` | `29001` | `9001` | `127.0.0.1` | `local` 下显式发布时激活 |
| `ports.gateway_web` | `nginx` | `8443` | 与宿主机端口一致 | `access.bind_ip` | `megaui` / `external` |
| `ports.gateway_git` | `nginx` | `9443` | 与宿主机端口一致 | `access.bind_ip` | `megaui`、`storage-only` / `external` |
| `ports.gateway_object` | `nginx` | `10443` | 与宿主机端口一致 | `access.bind_ip` | `megaui`、`storage-only` / `external` |
| `ports.gateway_ssh` | `nginx` | `2222` | 与宿主机端口一致 | `access.bind_ip` | `megaui`、`storage-only` / `external` / `ssh.enabled=true` |

当 `access.scope=local` 且 `ssh.enabled=true` 时，`mega2` 在回环 `127.0.0.1` 暴露/监听 `ports.mega2_ssh`（默认 `2222`）；当 `access.scope=external` 且 `ssh.enabled=true` 时，`nginx` 在 `access.bind_ip:ports.gateway_ssh` 终结外部 SSH 流式入口，同时除非显式指定，`ports.mega2_ssh` 自动将 `mega2` 内部回环 SSH 分离至 `12222`（若 `ports.gateway_ssh == 12222` 则使用 `12223`）。

`compose_gen.py` 对全部 bridge 端口映射覆写强制生成 `ports: !override` YAML 标签，彻底替代根模板原有端口列表，消除修改数据库等端口后（例如改为 `127.0.0.1:25433:5432`）同时残留默认旧端口（如 `15433`）的双监听问题；对于 Linux `network_mode: host` 服务（`mega2`、`megaui-next`、`megaui-collab`），不生成 `ports:`，而是同步改写 `command`（`--host`/`-p`/`--ssh-port`）、`PORT`/`MEGA_COLLAB_PORT` 环境变量及 `healthcheck.test`。在任何覆写或状态文件写盘前，静态 `(bind_ip, port)` 碰撞校验会以 `PORT_CONFLICT` 拦截冲突的激活角色（含 `0.0.0.0` 通配重叠）并列出全部冲突键名，同时严格排除未激活角色（如 `storage-only` 下的 `ports.web`/`ports.collab`/`ports.gateway_web`、`local` 下的 `ports.gateway_*`、`ssh.enabled=false` 时的 SSH 端口，以及 macOS 下未显式发布的 DB/Redis/RustFS 端口）。主动宿主 TCP 探测、重装自占端口豁免与依赖 URL 重算规则见第 16 节。

## 16. 主动宿主端口冲突探测、重装自占豁免与依赖 URL 重算（DL-83）

在 `main()` 调用 `apply_stack --probe-ports` 启动 `docker compose up`（以及关闭旧网关或修改数据卷）之前，`compose_gen.py probe-ports` 对照 `--base-json $TMP_DIR/final.json` 进行统一校准——当提供 Compose 配置时，仅针对 `services` 中存在且已实际发布端口的受管服务推导待探测 TCP 角色（在重叠校验、合法性校验、探测与避让分配前统一排除在 `services` 中缺席的服务角色以及空 `ports: []` 或纯 UDP 发布的 bridge 角色——在严格/`--auto-avoid` 模式下与空发布一致放行、而在 `--apply-avoidance` 下以 `INVALID_VALUE` 拒绝缺席或未发布的受管角色，同时保留无 Compose 配置时的纯 Schema 探测）；在展开端口区间后按精确归一化的 `(service, tcp, target, bind_ip, published)` 端点对账：显式角色保持精确匹配校验，未显式覆写的默认角色按同目标首条声明规则确定性校准端口（存在未解决的 `< 1024` 低位角色或未发布 bridge 角色时延后跨角色 Schema 校验至避让解决阶段，防止其他角色复用旧默认端口时误触发 `PORT_CONFLICT`），同时继续探测并保留所有候选或额外映射（含低位 `1..1023` 保留 TCP 端点及 `local` 下激活的 `ports.rustfs_console` 等规则）；对于 `network_mode: host` 服务（含 `mega2`、`megaui-next`、`megaui-collab` 及带标签的 `nginx` 网关绑定地址与角色端口），同步将非显式配置校准为渲染 Compose 的 `command`/环境变量/标签实际监听参数并保留多服务各自独立端点，而对应角色在当前模式/作用域下未激活的额外发布统一归为非受管保留端点（拒绝 `--apply-avoidance` 宣称成功），全部校准端口及重算后的 `auto` URL（包括在校准 `access.bind_ip` 改变有效主机地址时重算全部依赖主机的 `auto` URL 并保留所有 `explicit`/`explicit-empty` 覆写）一并写入 `--apply-avoidance` 返回状态（且当仅 `ports.gateway_ssh` 在互不重叠的 `access.bind_ip` 上跨 `12222` 避让迁移时，完整保留已探测的隐式 `ports.mega2_ssh` 原端口 `12222` 或 `12223`（并记录为显式值）而不发生意外漂移）且逐一核验每个激活角色的 `(role, bind_ip, port)` 均与已探测或重探测避让端点一致，若与显式状态冲突则以 `PORT_CONFLICT` 拒绝，若受管角色被校准至不可落盘的低位端口（`< 1024`）且未被避让替换至 `1024..65535`，或内部服务使用非回环绑定地址、或网关绑定地址分裂不可统一表示，则 `--apply-avoidance` 直接以 `INVALID_VALUE` 失败关闭而绝不返回陈旧默认端口、绑定地址或 URL——随后对所有生效激活的宿主 `(bind_ip, host_port)` 执行真实 IPv4 TCP `bind()` 可用性探测，同时忽略未激活的纯 Schema 默认角色（`storage-only`、`local`、未开启 SSH 或 macOS 未显式发布的内部端口）。对于非 root 调用方在低位特权 TCP 端口（`< min(1024, ip_unprivileged_port_start)`）仅当 `bind()` 返回 `EACCES` 时的保留映射（绝不涵盖 `EPERM`、`root` 调用方或 `>= 1024` 端口；Docker daemon / OrbStack 仍可正常发布特权端口），探测器必须执行真实成功的不依赖特权可用性与监听核验（Linux 须 `ss` 退出码 `0` 或 `/proc/net/tcp{,6}` 实际可读成功，而非仅凭工具文件存在；macOS/BSD 结合 `INADDR_ANY` 内核绑定探测及 `netstat -an -p tcp` 合并 `lsof`，从而检出非 root `lsof` 或受限 `netstat` 不可见的 root 守护进程如 `cupsd`）与项目重装豁免（自属容器判定 `exempt_self`、外部监听以 `PORT_IN_USE` 阻断并给出 `>= 1024` 建议、不依赖特权的核验确认无冲突监听方放行 `available`、若不依赖特权的检查失败或不可用／无法归属证明则一律以 `PORT_EXEMPTION_CHECK_FAILED` 失败关闭），而在遇到 `EPERM` 或在 `>= 1024` 非特权端口／以 `root` 身份遇到 `EACCES` 时一律以 `PORT_BIND_PERMISSION_DENIED` 失败关闭。交互式 `assign_ports` / `choose_port` 按归一化 `(bind_ip, port)` 跟踪已选端口（对不同具体绑定 IP 保留独立端口，对通配重叠执行冲突校验，并将原始 `ip:port` 预留传入 `dl83_suggest_port`）并优先调用按地址与项目校验的 `compose_gen.py check-port`（`dl83_check_port`）后再回退至裸端口 `OUR_PORTS` 兜底——即便 `lsof`/`ss` 返回为空或失败仍执行可用性核验并利用进程列表补充占用诊断，遇到 `BIND_ADDRESS_UNAVAILABLE`（退出码 `3`）或未预期非零探针错误一律失败关闭，仅对退出码 `4` 发出告警并推迟至启动前严格复核——而 `apply_stack --probe-ports` 始终在拆除旧网关或修改卷之前执行最终严格核验。探测器严格识别并放行仅剩内核 `TIME_WAIT` 的端口（Linux 启用 `SO_REUSEADDR`，macOS 在 `EADDRINUSE` 后通过 `SO_REUSEADDR` 重试、对端 `0.0.0.0`/`127.0.0.1` 检查与监听套接字核对消歧），全程绝不启用 `SO_REUSEPORT` 或 `listen()`，并在每次探测后立即关闭套接字（起栈前宿主提取、bridge 目标端口解析、覆写配置渲染改写与重装自占发现统一将容器 `entrypoint` 与 `command` 合并为有效参数并共享同一 `mega2` CLI 命令解析器——先剥离可识别的 `tini`、`dumb-init`、`docker-init`、`catatonit`、`env`（不含 `env -S` 及 `--split-string`，含 GNU 长选项前缀缩写如 `--split=`/`--s=`）等初始化/环境包装器前缀，同时对 `network_mode: host` 下使用 `/bin/sh -c`、`env -S` 等未识别包装器、未知子命令或缺少/`null` `command`（继承镜像默认命令且无完整解析 `entrypoint`）的 `mega2` 调用保持失败关闭——继续探测保留的激活 Schema 角色以保留已证明的 `PORT_IN_USE` 冲突，并在不执行包装器文本的前提下禁止返回 `ok=True`，直接以带键 `INVALID_CONFIG`（`compose.mega2`）拒绝（同时 bridge 模式 `mega2` 与无 Compose 的纯 Schema 调用不受影响）——统一按 `service http`、`service ssh`、`service multi <services...>` 解析 Clap 默认监听 `127.0.0.1:8000` / `2222`（即便省略 `--host`/`-p`/`--port`/`--ssh-port`），并严格依据选中子命令/位置服务列表判定 HTTP/SSH 激活以避免仅启 HTTP 的 `service multi http` 因附带未使用 `--ssh-port` 而误阻断或误认豁免；当 `network_mode: host` 的 `mega2` 显式仅启用部分服务如独立 `service ssh` 或 `ssh.enabled=true` 时配 `service http` / `service multi http`，未选中 Schema 角色从重叠校验、严格探测与 `--auto-avoid` 建议中排除；`ports_override_model` 改写 `command` 时保留 `entrypoint` 边界，并在 `--apply-avoidance` 返回前以 `INVALID_VALUE` 拒绝不可落盘的缺席角色或无法在不改写 `entrypoint` 前提下完成重写的拆分命令；同样地，`network_mode: host` 的 `nginx` 统一从容器 `entrypoint`/`command` 解析其实际生效的根配置文件、相对 `include` 前缀目录（`dirname(root_conf)`）与最后生效的一条 `-g` 全局指令（剥离可识别初始化/环境包装器与 `/docker-entrypoint.sh`，支持 `nginx`/`nginx-debug` 的后覆盖生效 `-c`/`-p`/`-g` 及 `-e` 参数，当 `-c` 指定其他根配置时忽略未启用的默认 `/etc/nginx/nginx.conf`，并在起栈变更前对仅设 `entrypoint` 而无命令、不支持的二进制/包装器/选项或未挂载解析的 `-c` 目标以 `INVALID_CONFIG` `compose.nginx` 失败关闭），始终将受支持的挂载配置（跨已声明文件与目录容器挂载按 Docker 最长前缀挂载优先级解析上述生效根配置——显式根配置仅独家跟踪其自身的 `include` 有界安全解析图，按 Nginx `glob(3)` 逐段匹配通配符（含跨混合目录与文件挂载的目录段通配符，并严格保持最长前缀挂载优先），且不跨 `/` 也不匹配未显式点号开头的隐藏文件，命中符号链接、超过有界遍历深度的目录 `include` 通配、目录挂载遮蔽 `/etc/nginx/nginx.conf` 且无可读根配置，以及非 bind 挂载（如具名卷或 `tmpfs`）遮蔽生效配置或 `include` 路径，均以 `INVALID_CONFIG` `compose.nginx` 拒绝，仅在继承镜像默认根配置时纳入 `/etc/nginx/conf.d/*.conf`，同时仅在未被任何已声明容器挂载覆盖时忽略标准非监听内置文件如 `/etc/nginx/mime.types`；跨 `http`/`stream`/`mail`/`server` 上下文跟随 `include` 指令，并对未在自身或嵌套 `include` 中声明任何 `listen` 的 `http { server { ... } }` 块，按启动身份补充默认通配监听 `0.0.0.0:80`（root／未指定 Compose `user`，含前导零 UID `0` 如 `00`）或 `0.0.0.0:8000`（正 ASCII 数字 UID），若具名启动用户导致默认端口不确定则以 `INVALID_CONFIG` `compose.nginx` 拒绝，且绝不应用于 `stream` 块或含任意显式 `listen` 的 `server` 块；同协议与同地址族内的通配监听与具体 IPv4 监听在未指定 `bind`、`backlog=` 等独立绑定参数时统一折叠为单条 `0.0.0.0:<port>` 套接字，同时保持 `[::]:port ipv6only=off` 与具体 IPv4 监听独立判定）与 `ai.gitmega.*` 标签及激活 Schema 网关角色按归一化 `(bind_ip, port)` 统一对账，使一致端点仅计数一次，额外保留 `listen` 端口均以独立 `compose.nginx.port.<port>` 键名探测，跨协议、`bind` 独立绑定或跨服务绑定地址冲突则以 `PORT_CONFLICT` 失败关闭——在 `server` 或顶层上下文中跨换行、引号、转义与 `#` 注释完整解析 Nginx 指令，忽略非 TCP（`udp`、`quic`、`unix:`）与纯 IPv6 监听（同时计入双栈 `[::]:port ipv6only=off` 及映射至对应精确 IPv4 的 `[::ffff:ipv4]:port ipv6only=off`），仅接受点分十进制 IPv4（`ip:port` 或缺省 `80` 的裸 `ip`）、`*:port`、纯端口与 `< 64` 个端口区间，在起栈变更前对主机名、`$` 变量、裸 `*`、缩写或非标准 IPv4、未带 `ipv6only=off` 的 IPv4 映射 IPv6 地址、`>= 64` 端口区间、不可解析的含监听上下文 `include` 指令、命中符号链接或格式错误的 TCP `listen` 指令以 `INVALID_CONFIG`（`compose.nginx`）拒绝，并与重装发现共享同一有界挂载/`include` 解析集合且在发现阶段失败关闭而不伪造豁免）：

- **外部占用阻断与自动避让**：若激活映射 `(bind_ip, port)` 被存活进程占用且不在豁免集合中，严格模式与 `--auto-avoid`（未应用避让）均以退出码 `2` 及结构化 JSON `PORT_IN_USE` 阻断起栈并列出全部冲突键名（`--auto-avoid` 附带 `suggestions`）；仅 `--auto-avoid --apply-avoidance` 在成功将建议写入状态后返回 `0`。`compose_gen.py suggest-port`（以及向导交互冲突提示调用 `dl83_suggest_port`）会在同一 `bind_ip` 上检索空闲可用端口并避开已保留的激活绑定（含 `0.0.0.0` 通配重叠）。不可绑定地址一律以 `BIND_ADDRESS_UNAVAILABLE` 失败关闭。
- **既有现役项目重装豁免**：同项目原地重装或升级（`RECREATE=1`、`--exempt-project <project>`）时，`discover_project_active_ports()` 通过 `docker ps`/`inspect` 识别并仅豁免属于该项目 `com.docker.compose.project` 的非重启中、非失效且处于运行态的容器端口（严格排除已停止或 `Restarting=true`/`Dead=true` 容器、`com.docker.compose.oneoff=true`、不同 `com.mega2.authority_root`、纯 UDP 端口及其他项目容器），同时覆盖 Docker bridge 运行时 `NetworkSettings.Ports`（仅采信具名非空字符串型合法 IPv4 `HostIp` 的运行时发布记录，绝不把缺失、`null`、空串或非字符串 `HostIp` 隐式视作 `0.0.0.0`，亦绝不采信 IPv6 `::` 条目或纯 `HostConfig.PortBindings`）与 Linux `network_mode: host` 监听（`mega2` 与起栈前提取一致地合并 `Entrypoint` 与 `Cmd`/`command`，先剥离 `tini`、`dumb-init`、`docker-init`、`catatonit`、`env`（不含 `env -S` 及 `--split-string`，含 GNU 长选项前缀缩写）等已识别初始化/环境包装器后再经共享 `service http`/`ssh`/`multi` 解析器处理，使带初始化包装器的自定义 `images.mega2` 容器继续保留 AC6 重装自占豁免，同时准确还原 `127.0.0.1:8000`/`2222` 默认端口、拒绝为 `service multi http` 上未启用的 `--ssh-port` 误授豁免，并在无法识别 shell/脚本包装器时失败关闭而不授予自占豁免，`megaui-next`、`megaui-collab` 及按相同 `entrypoint`/`command` 根配置、末条 `-g` 参数、隐式 `http` `server` 默认监听与同协议通配折叠规则有界且安全读取挂载与 `include` 引入的 `nginx` 配置（当包装器/选项或启动身份不确定、`-c` 目标未挂载、深度越界或非 bind 挂载遮蔽时均失败关闭而不伪造豁免））。`network_mode: host` 豁免要求 `State.Pid > 0` 并跨合并后的 `lsof`、`ss -H -ltnpe` 与 `/proc/net/tcp{,6}` 记录提供正向归属证明（避免 `lsof` 仅在其它地址部分可见时掩盖目标监听）：当监听 PID 可见时，任一重叠 `LISTEN` 套接字必须归属于 `State.Pid` 进程树（发现外部 PID 或混合场景即以 `PORT_IN_USE` 失败关闭）；当非 root `docker` 用户组安装器无法读取套接字 PID 时，必须同时满足 `ss -H -ltnpe` / `/proc/net/tcp{,6}` 的 UID 属于容器 PID 子树 UID 且通过 `docker exec` 在容器 PID 命名空间内确认该套接字 inode 归属（先尝试容器默认用户以支持 `megaui-next` `uid 1001` 等单非 root 容器，遇多 UID `/proc/*/fd` 无权读取时再重试 `--privileged -u 0`，并严格区分“已证伪不存在”与“不可读/不可验证”，前者以 `PORT_IN_USE` 拦截，后者以带键 `PORT_EXEMPTION_CHECK_FAILED` 失败关闭）。`0.0.0.0 -> 127.0.0.1` 收窄可豁免，但 `127.0.0.1 -> 0.0.0.0` 扩宽或切换至外部占用端口仍被阻断；Docker 检查异常一律以 `PORT_EXEMPTION_CHECK_FAILED` 失败关闭。
- **依赖 `auto` URL 选择性重算与显式保留**：调整端口映射时（`options_schema.recompute_port_dependent_urls` / `apply_port_updates` / `compose_gen.py recompute-urls`），仅重算依赖被修改端口且状态为 `auto` / `unset` 的派生 URL（如 `mega2.public_url`、`megaui.app_url`、`megaui.auth_url`、`megaui.trusted_origins`、`megaui.collab_url`、`megaui.collab_public_url`、`mega2.object_storage_url`、`gateway.*_url`，macOS `local` 仍固定 `.orb.local:9000`），完整保留所有 `explicit` / `explicit-empty` 手填值与无关配置不变，非法或低优先级变更原子拒绝、不污染原状态。

## 17. 镜像与重启策略（DL-26）

九个规范镜像键与四份根 Compose 文件保持同步（在构建与测试阶段从这四份模板抽取并做漂移校验，同时内置于独立单文件 `deploy-local.sh` 中执行）：`images.mega2`、`images.postgres`、`images.redis`、`images.rustfs`、`images.rustfs_init`、`images.megaui_next`、`images.megaui_collab`、`images.website_db_init`、`images.nginx`。在操作者设置 `images.tag` 之前，原有 `@sha256` 摘要与仓库主机名保持不变。

非空且已写明的 `images.tag` 必须满足 OCI 标签语法（`[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}`），会改写**全部**渲染服务引用的标签（包括 `postgres`、`redis`、`rustfs`、`rustfs-init`、`nginx` 等第三方镜像）、完整保留私有仓库 `host:port` 与路径前缀并去掉末尾 `@sha256` 摘要。仅当所有渲染服务统一镜像仓库标签时使用 `images.tag`，否则请分别设置各服务的 `images.<service>` 键。`images.pull_policy` 取 `always`、`missing` 或 `never`；包括 `access.scope=external` 时激活的 HTTPS 网关 `nginx`（无论是否开启 SSH）在内，所有渲染服务均应用该拉取策略与解析后的镜像，起栈及辅助拉取命令也同步使用该经校验的生效策略。

私有仓库前缀与 `images.tag` 完整示例（`images.mega2` 设为 `registry.example:5000/team/mega2:latest` 且 `images.tag` 设为 `rc1` 时，最终渲染为 `registry.example:5000/team/mega2:rc1`）：

```bash
./deploy-local.sh \
  --set images.mega2=registry.example:5000/team/mega2:latest \
  --set images.tag=rc1 \
  --set images.pull_policy=never \
  --set runtime.restart_policy=on-failure \
  --print-config
```

`--print-config` 输出包含 `paths`、`provenance`、`value_states` 与 `values` 的扁平键文档（节选）：

```json
{
  "provenance": {
    "images.mega2": "cli",
    "images.pull_policy": "cli",
    "images.tag": "cli",
    "runtime.restart_policy": "cli"
  },
  "value_states": {
    "images.mega2": "explicit",
    "images.pull_policy": "explicit",
    "images.tag": "explicit",
    "runtime.restart_policy": "explicit"
  },
  "values": {
    "images.mega2": "registry.example:5000/team/mega2:latest",
    "images.pull_policy": "never",
    "images.tag": "rc1",
    "runtime.restart_policy": "on-failure"
  }
}
```

`runtime.restart_policy` 支持 `no`、`on-failure`、`always`、`unless-stopped`（默认 `unless-stopped`），注入到包括 `rustfs-init` 与激活态 `nginx` 在内的全部长驻服务；`website-db-init` 始终固定 `restart: "no"`。`storage-only` 输出不包含 `megaui-next`、`megaui-collab` 和 `website-db-init`，`access.scope=local` 不包含 `nginx`。

旧键重叠说明：`images.megaui`、`images.megaui_db_init`、`images.gateway` 作为兼容别名分别归一化至 `images.megaui_next`、`images.website_db_init`、`images.nginx`（包含读取已保存的 `deploy-state.json`）；`images.restart_policy` 保留为可空旧版回退键，仅在 `runtime.restart_policy` 未以同等或更高优先级设置时生效。非法 OCI 标签、控制字符（包含环境变量修剪前的原始输入）或缺失必需状态键会在写任何文件之前原子拒绝；仓库根下四份 Compose 文件全程保持零修改。

`--print-config` 只打印解析后的值，绝不写入 `deploy-state.json`、Compose 片段或 `*.env` 密钥文件：普通与 `--dry-run` 模式保持严格只读，仅当非 `--dry-run` 的 `--print-config` 同时传入 `--secret-file` / `--secret-fd` 时，才会以 `0700` 确保 `$DEPLOY_DIR/secrets/$PROJECT/` 目录就绪（不落盘状态文件或 Compose 文件）。向导 `apply_stack` 才是渲染边界，会根据已保存的 `deploy-state.json`、`MEGA2_CONFIG`、`MEGA2_DEPLOY_PULL_POLICY` 与向导选择写出 `dlwb-override.yml`。未进入向导的公开 `--set` 调用本身不会渲染该覆写文件。

当 `apply_stack` 将下载的基础 Compose 文件发布到 `$STATE_DIR`（或读取位于 `$STATE_DIR` 内及已存在同级锁文件的基础 Compose 文件）时，并发进程通过同级 `0600` 非符号链接锁文件 `.dl26-compose-<sha16>.lock` 协调互斥（取自规范且保留大小写的父目录下基础文件名的 SHA-256 前 16 位十六进制摘要——在 macOS APFS 等大小写不敏感文件系统上［在 Darwin 通过 `_PC_CASE_SENSITIVE` `pathconf` 检测并辅以零写入别名探测回退］会先对文件名执行大小写折叠，从而使大小写变体别名及初始缺席或重命名后的目标共用同一把锁；`--dry-run` 与 `--print-config` 绝不创建该锁文件）。写入进程在快照、带发布标记的原子基础文件发布、覆写文件发布及启动前 Compose 读取期间全程持有排他 `flock`（发布始终绑定至目标常规文件而不跟随符号链接），并发读取进程持有共享 `flock`；非阻塞竞争一律失败关闭且不改动覆写文件、容器或数据卷（分别报 `Shared base Compose file is locked by another installation: ...` / `Shared base Compose file is locked by another writer: ...`）。针对符号链接或大小写变体形式的基础 Compose 输入，读取进程会先解析规范目标常规文件（存在时通过 `F_GETPATH` 或目录项精确匹配还原磁盘目录与文件名的真实大小写，解析失败则失败关闭）以进行规范 `$STATE_DIR` 归属判断并选择 `.dl26-compose-<sha16>.lock`，在持有该共享锁后重新校验符号链接绑定及目标指纹，并在保留 `--project-directory` 的前提下读取已校验的目标常规文件。此外，`load_rendered_config` 会在预览读取前后校验基础 Compose 文件的 `dev:ino:size:sha256` 指纹（将符号链接解析至其目标常规文件，或为 `ABSENT`），并在读取受管的 `$STATE_DIR` 基础文件或已存在同级锁文件时针对解析后的目标文件持有共享 `.dl26-compose-<sha16>.lock`（`--dry-run` 与 `--print-config` 绝不创建锁文件），从而将向导缓存的 `config.json` 预览快照绑定至该指纹；`apply_stack` 在持有有效锁（受管/已存在时的同级 `.dl26-compose-<sha16>.lock` 以及安装锁）后、消费缓存输入或读取已校验目标常规文件之前会重新核对符号链接绑定与目标文件指纹，若检测到预览期间或预览后漂移则直接失败关闭（`Base Compose file changed during preview: ...` / `Base Compose file changed after preview: ... Run a fresh preview before applying.`），绝不静默覆盖较新的共享基础文件。

## 18. Traces 服务标识与 Cedar 策略开关（DL-08）

`options_schema.py` 登记安装器与 `compose_gen.py` 消费的 Traces 与 Cedar 开关：

| 选项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `traces.enabled` | boolean | `false` | 启用 Traces 归档服务。 |
| `traces.server_id` | string | 自动生成 | 规范非全零 UUID；首次开启时生成并持久化。 |
| `traces.scope` | string | 未设置 | 可选非空 scope 标签，注入为 `MEGA_TRACES__SCOPE`。 |
| `cedar.enforcement` | enum | `off` | `off`、`shadow` 或 `enforce`；非 `off` 时必须 `monorepo.push_policy=review`。 |
| `cedar.policy_path` | path | 未设置 | 可选宿主 Cedar 策略文件；当 enforcement 非 `off`（或 `--non-interactive`）且显式设置时，必须为存在且可读的普通文件，并以只读方式挂载到 `/run/mega2/cedar-policy.cedar`。 |
| `monorepo.push_policy` | enum | 按模式推导（`review` / `trunk`） | `trunk` 或 `review`；`megaui` 模式默认为 `review`，`storage-only` 模式默认为 `trunk`。 |

会改写配置的 `./deploy-local.sh --set traces.enabled=true`（或 `--set=traces.enabled=true`）
会生成 version 4 非全零 UUID，记为 explicit（`provenance` 为 `generated`），
并在校验通过后于解析出的目标 `deployment.deploy_dir` 下通过 `.dl08-server-id.lock`
锁保护一次性持久化，后续命令复用同一 `traces.server_id` 且不会污染其他部署目录。
并发首次开启时采用先写入者的标识。`derive_values`、`state-from-env`（向导确认前的种子读取）、
`--print-config`、`config show` 与 `--dry-run` 保持纯函数与只读，不创建 `.dl08-server-id.lock`
也不写 `deploy-state.json`。非法的 `traces.server_id` 会在写入任何状态之前以
`INVALID_TRACES_SERVER_ID` 拒收；在 `traces.enabled=true` 时显式传入空值或 null 的
`traces.server_id` 会以 `TRACES_SERVER_ID_REQUIRED` 拒收，而 `traces.enabled=false`
时允许缺少 `traces.server_id`。纯空白的 `traces.scope` 会在写盘前以 `INVALID_VALUE`
拒收，且 `traces.scope` 与绑定挂载路径中的 `$` 会在 Compose YAML 输出边界转义为 `$$`。
`traces.enabled` 开启时，`compose_gen.py` 仅向 `mega2` 服务注入
`MEGA_TRACES__ENABLED`、`MEGA_TRACES__SERVER_ID` 与可选的 `MEGA_TRACES__SCOPE`；
`cedar.enforcement` 为 `shadow` 或 `enforce` 时注入 `MEGA_CEDAR__ENFORCEMENT` 与
`MEGA_MONOREPO__PUSH_POLICY=review`（要求 `monorepo.push_policy=review`，否则以
`CEDAR_POLICY_CONFLICT` 拒收；因此 `megaui` 模式开箱即用，而 `storage-only` 模式需显式设置
`monorepo.push_policy=review`）。由于 `mega2` 直接读取仓库内的 `/.mega_cedar.json`
且不接受 `MEGA_CEDAR__POLICY_PATH`，`compose_gen.py` 绝不注入 `MEGA_CEDAR__POLICY_PATH`。
当运维显式提供非空 `cedar.policy_path` 时，若其不是已存在且可读的普通文件（包含显式
`--non-interactive` 场景，且随后的 `--set deployment.non_interactive=false` 不能跳过该检查），
`options_schema.py` 会以 `CEDAR_POLICY_FILE_MISSING` 失败中止，有效时由 `compose_gen.py`
将其只读挂载到 `/run/mega2/cedar-policy.cedar`。所有开关关闭时不向任何容器环境注入变量。
安装门控 `dl08_cedar_install_guard` 会逐一核验每条 `MEGA_CEDAR__ENFORCEMENT`（同时支持
YAML 映射与列表语法）是否为 `off`、`shadow` 或 `enforce`，要求
`MEGA_MONOREPO__PUSH_POLICY=review`，允许省略 `cedar.policy_path`，并在存在只读挂载或状态路径时先将
Compose 转义的 `$$` 解码为 `$` 再核验对应的可读普通文件及其与状态路径的一致性。

```bash
./deploy-local.sh --set traces.enabled=true
./deploy-local.sh --set=traces.enabled=true --print-config
./deploy-local.sh --set cedar.enforcement=shadow --print-config
./deploy-local.sh --mode storage-only --set cedar.enforcement=shadow \
  --set monorepo.push_policy=review --set cedar.policy_path=/etc/mega2/team.cedar --print-config
```

## 20. OCI、制品与 Git 写策略开关（DL-44）

`options_schema.py` 以强类型登记全部写策略开关，`compose_gen.py` 将解析后的决策渲染进
`mega2` 服务：

| 选项 | 类型 | 默认值 | 渲染变量 |
| --- | --- | --- | --- |
| `oci.enabled` | boolean | `true` | `MEGA_OCI__ENABLED`（`"true"` 或显式 `"false"`） |
| `oci.accept_user_tokens` | boolean | `false` | `MEGA_OCI__ACCEPT_USER_TOKENS`（仅 OCI 启用时注入） |
| `oci.max_upload_chunk_bytes` | size | `1073741824` | `MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES`（字节值，仅 OCI 启用时注入） |
| `artifacts.enabled` | boolean | `true` | `MEGA_ARTIFACTS__ENABLED`（与 `features.artifacts_enabled` 协同） |
| `git.push_auth` | enum `token`/`none` | `none`（`storage-only` 本机）/ `token`（`external`）/ 省略（`megaui` review） | `MEGA_GIT__PUSH_AUTH`（仅本机 trunk 注入；`external` 网关与 `review` 形态省略） |
| `git.anonymous_access` | boolean | `true`（`local`）/ `false`（`external`） | `MEGA_GIT__ANONYMOUS_ACCESS`（本机作用域注入；`external` 网关省略以保留 `gateway.json` 的 `"false"`） |

`oci.max_upload_chunk_bytes` 接受整字节数或 `K`/`M`/`G` 容量单位，有效范围为
`1 MiB`（`1048576` 字节）至 `64 GiB`（`68719476736` 字节），因此 `1G` 解析为
`1073741824`、`64G` 可接受，而 `65G` 或 `1T` 超出 `64 GiB` 上限并以
`INVALID_VALUE` 拒收。兼容拼写 `oci.max_layer_size` 与环境变量别名
`MEGA2_OCI_MAX_LAYER_SIZE` 规范化到 `oci.max_upload_chunk_bytes`。非法单位（如
`1Q`）会在触及任何状态文件或部署目录之前以 `INVALID_VALUE` 拒收，`--non-interactive`
模式同样如此。`oci.enabled=false` 时显式输出 `MEGA_OCI__ENABLED` 为 `"false"`（覆盖
根 Compose 的 `"true"` 默认值），同时省略上传上限与用户令牌变量。除非显式指定
`monorepo.push_policy`，有效形态在 `megaui` 中默认为 `review`、在 `storage-only` 中默认为
`trunk`。在 `local` 作用域下直接输出 `MEGA_GIT__ANONYMOUS_ACCESS`，`storage-only` 默认
保留根 Compose 的 `git.push_auth=none`，`review` 形态省略 `MEGA_GIT__PUSH_AUTH`；本机
trunk 模式下显式指定 `git.push_auth=token`（未配置 `[[git.push_tokens]]`）触发
`GIT_PUSH_AUTH_CONFLICT`。在 `external` 作用域下覆写文件省略
`MEGA_GIT__ANONYMOUS_ACCESS` 与 `MEGA_GIT__PUSH_AUTH`，绝不覆盖 `gateway.json` 的
`false` / `token` 设定；显式指定 `git.anonymous_access=true` 或 `git.push_auth=none`
同样触发 `GIT_PUSH_AUTH_CONFLICT`。当有效 `git.push_auth=none` 且 `git.anonymous_access=false`，
或在 `review` 形态显式设置 `git.push_auth` 时，均触发 `GIT_PUSH_AUTH_CONFLICT`；
在 `oci.enabled=false` 时开启 `oci.accept_user_tokens` 触发 `OCI_FLAG_CONFLICT`。

```bash
./deploy-local.sh --set oci.max_upload_chunk_bytes=1G --print-config
./deploy-local.sh --set deployment.mode=storage-only --set git.push_auth=none --print-config
```


## 21. MegaUI 自动化选项与 Feishu SSO（DL-28）

`options_schema.py` 将原先仅 TUI 专属的 MegaUI 配置项以显式 `MEGA2_*` 环境变量别名
（不读取 `AI_API_KEY`、`SMTP_PORT`、`AUTH_MODE` 等无前缀宿主环境变量）连同
Feishu 专用变量 `FEISHU_ENABLED`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET` 与
`ENTERPRISE_OTP_HMAC_KEY` 登记进 Schema。向导中的 `DL_*` 选择通过
`compose_gen.state_from_env` 以更高优先级汇入，确保 Schema 默认值或宿主环境变量不会覆写
TUI 选择；向导重跑或清空重建会自动从已保存的 `megaui-next`（或 `megaui-next.env`）恢复
`FEISHU_APP_ID` / `FEISHU_APP_SECRET`，无需手动重新导出。`compose_gen.dl28_megaui_env`
仅把非 `default` 来源的选项渲染进 `megaui-next`。

| 选项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `megaui.feishu.enabled` | boolean | `false` | 必须同时提供 `megaui.feishu.app_id` 与 `megaui.feishu.app_secret`，否则报 `FEISHU_CREDENTIALS_REQUIRED`（含 `updates=` 延迟更新路径）。 |
| `megaui.feishu.app_id` | 秘密字符串 | 未设置 | 由 `secrets_mgr.write_model` 以 `FEISHU_APP_ID` 发布至 `0600` 的 `megaui-next.env`（仅限 `megaui-next`，`secure_compose` 会从内联环境剥离）。 |
| `megaui.feishu.app_secret` | 秘密字符串 | 未设置 | 由 `secrets_mgr.write_model` 以 `FEISHU_APP_SECRET` 发布至 `0600` 的 `megaui-next.env`（仅限 `megaui-next`，`secure_compose` 会从内联环境剥离）。 |
| `megaui.feishu.otp_hmac_key` | 秘密字符串 | 自动生成 | 规范的无填充 32 字节 base64url（同时以 `ENTERPRISE_OTP_HMAC_KEY` 发布至 `megaui-next.env`）；非规范或非法输入以 `INVALID_OTP_HMAC_KEY` 拒收。 |
| `megaui.auth.mode` | enum `standard`/`enterprise` | `standard` | 仅在显式配置或 Feishu 启用时输出（Feishu 启用时强制为 `enterprise` 并注入 `AUTH_PROVIDER=feishu`）。 |

`compose_gen.build_model` 与 `compose_gen.render_state` 保持纯函数语义，不落盘写入任何文件。
在 `prepare` / `commit_*` 阶段，待目标路径、凭据、已有密钥文件及端口检查通过后，
`compose_gen.py` 在私有目录锁下同时暂存覆写文件与经 `fchmod` 设为 `0600` 的
`$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY`（32 字节 `secrets.token_bytes` 经
`urlsafe_b64encode` 去除 `=` 填充）并记录可恢复的提交日志，任一步失败（含目录 `fsync` 或
重命名中断恢复）均原子回滚双文件；`apply_stack` 回滚清单同样纳管
`private/ENTERPRISE_OTP_HMAC_KEY`。已有合法密钥文件会被原样复用而不重写，常规 `wipe`
重建可完整保留身份绑定。秘密值中的 `$` 会转义为 `$$` 以通过 Compose 插值，
`secrets_mgr.py` 负责将 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`ENTERPRISE_OTP_HMAC_KEY` 与
`SMS_AUTH_TOKEN` 发布进仅限 `megaui-next` 的 `0600` `megaui-next.env`（`secure_compose`
继续从内联环境剥离），`--print-config` 与 `compose_gen.dl28_public_env` 将全部秘密渲染为
`"<redacted>"`，流式 `tui_run` / `dl28_run_stderr_to_log` 与安装日志捕获路径会在写入
`$TUI_LOG` 前基于原始行单次区间匹配，对无引号、单双引号、JSON 字段、自动生成 OTP 密钥、
状态文件来源及重叠秘密值完成脱敏。

```bash
./deploy-local.sh --set megaui.feishu.enabled=true \
  --secret-file megaui.feishu.app_id=/run/secrets/feishu-app-id \
  --secret-file megaui.feishu.app_secret=/run/secrets/feishu-app-secret --print-config
```


## 22. 自备 TLS 证书与公共 CA 路径（DL-29）

`options_schema.py` 登记 `tls.mode`（默认 `auto-ca`，或 `custom`）、`tls.cert_file`、
`tls.key_file` 与 `tls.ca_file`，并提供 `MEGA2_TLS_MODE`、`MEGA2_TLS_CERT_FILE`、
`MEGA2_TLS_KEY_FILE`、`MEGA2_TLS_CA_FILE` 环境变量别名。`tls_gateway.py` 会在触及任何
安装目录或凭据状态前，从已保存状态、`--config`、`DL_CONFIG_FILE` 或 `MEGA2_CONFIG`、环境变量
别名以及在已导出时的 `DL_SET_OPS_JSON` 解析 `tls.*`，因此非法模式（如 `customm`）会以
`INVALID_VALUE` 拒收，而缺少 `tls.cert_file` 或 `tls.key_file` 的 `tls.mode=custom` 会在
任何状态写入前以 `TLS_CUSTOM_FILES_REQUIRED` 拒收。交互式向导读取同一套已保存状态、配置路径
与 `MEGA2_TLS_*` 别名，目前不会导出 `DL_SET_OPS_JSON`。TLS 解析会跳过无关的端口角色冲突检查，
因此仅本机或纯存储安装不会被误报为 TLS 配置无效。公共 CA 证书的 SAN 仍必须覆盖绑定 IP；
只签给公网 DNS 名的证书通常无法覆盖私有局域网绑定地址。

`scripts/deploy_local/py/tls_gateway.py` 在挂载 Nginx 之前先于私有暂存目录内拷贝并校验自备
材料，并且只发布这些不可变暂存字节：证书公钥必须与私钥公钥一致（`TLS_CERT_KEY_MISMATCH`）、
证书必须处于有效期内（`TLS_CERT_NOT_YET_VALID` / `TLS_CERT_EXPIRED`）、SAN 必须覆盖对外绑定
IP 与可选 DNS 名含单级通配符（`TLS_SAN_MISSING`）、私钥权限必须为 `0600` 或 `0400` 且不含
group/other 或执行位（`TLS_KEY_PERMISSIONS`），且所有输入必须是可读的非符号链接普通文件
（`TLS_FILE_UNREADABLE`）。信任链始终经 `openssl verify -purpose sslserver` 校验（并自动从
fullchain 证书中拆分中间证书传入 `-untrusted`）：未传入 `tls.ca_file` 时针对系统默认信任库校验
（`chain=system`，未受信任的自签名叶证书以 `TLS_CHAIN_INVALID` 拒收）；传入 `tls.ca_file` 时
仅针对该 CA 校验（`chain=provided`），并在 OpenSSL 支持时附加 `-no-CApath` 与 `-no-CAstore`。

| 拒绝码 | 含义 |
| --- | --- |
| `TLS_CUSTOM_FILES_REQUIRED` | `tls.mode=custom` 缺少证书或私钥路径。 |
| `TLS_FILE_UNREADABLE` | 输入缺失、不可读、为符号链接或非普通文件。 |
| `TLS_KEY_PERMISSIONS` | 私钥含 group/other 或执行权限位。 |
| `TLS_CERT_INVALID` / `TLS_KEY_INVALID` | 证书或私钥无法解析（含加密私钥）。 |
| `TLS_CERT_KEY_MISMATCH` | 证书与私钥不匹配。 |
| `TLS_CERT_EXPIRED` / `TLS_CERT_NOT_YET_VALID` | 证书已过期或尚未生效。 |
| `TLS_BIND_ADDRESS_INVALID` | 对外绑定 IP 无效。 |
| `TLS_SAN_MISSING` | SAN 未覆盖绑定 IP 或 DNS 名。 |
| `TLS_CHAIN_INVALID` | 证书未通过系统信任库或指定 CA 的 `sslserver` 链校验。 |

`tls.mode=custom` 时完全跳过私有 CA（`$GATEWAY_DIR/ca/`）生成步骤。`custom-preflight`
只校验自备材料并返回已校验字节，不会写入或激活 `$GATEWAY_DIR/tls/`，也不会创建
`tls-releases/` 版本。预检 JSON 中的 `mounts` 字段只是宿主机源路径的说明信息。
CLI 进程把这些字节暂存在进程退出时删除的临时目录中，因此网关命令会重新读取并再次校验原始输入。
只有 `custom-gateway` 会写入一个新的不可变版本目录
`$GATEWAY_DIR/tls-releases/`（`key.pem` 权限 `0600`）并激活它。Nginx 覆写以只读方式
（`:ro`）挂载该版本的 `/etc/mega-tls/server.crt` 与 `/etc/mega-tls/key.pem`。覆写 JSON
会先写入同目录临时文件并同步，然后才替换先前目标文件。此前的 TLS 版本与
`$GATEWAY_DIR/tls/` 会一直保留到该覆写落盘且激活成功；因此覆写写入失败时，先前证书对与
先前覆写保持不变。若激活已把新证书对改名为 `tls/`，随后目录同步失败，会先恢复先前的
`tls/` 证书对再返回错误。更旧版本只在网关成功启动后清理，因此后续安装失败仍可恢复先前覆写，
并找到该覆写挂载的版本。成功启动后的清理会保留当前版本、一个上一回滚版本，以及仍被当前覆写
引用的路径。向导回滚快照也会恢复当前 `tls/` 版本。启动后的 HTTPS 健康检查与汇总输出严格按解析模式
分支：省略 `tls.ca_file` 时使用 `curl` 默认系统信任（不传 `--cacert`），提供
`tls.ca_file` 时使用该 CA 证书，仅 `auto-ca` 模式使用 `$GATEWAY_DIR/ca/ca.crt`。
汇总分别标注叶证书（`tls/server.crt`）以及在提供 CA 文件时的 CA 证书（`tls/ca.crt`），
并给出各自的 SHA-256 指纹。

```bash
MEGA2_TLS_MODE=custom MEGA2_TLS_CERT_FILE=/etc/mega2/tls/server.crt \
MEGA2_TLS_KEY_FILE=/etc/mega2/tls/key.pem ./deploy-local.sh --print-config
```

## 23. 私有 CA 生命周期、398 天门控与 397 天叶证书（DL-86）

`scripts/deploy_local/py/tls_gateway.py` 负责 `tls.mode=auto-ca` 的生命周期。私有 CA 目录
`ca/` 权限恒为 `0700`（否则 `TLS_CA_DIR_PERMISSIONS`），根证书位于 `ca/ca.crt`，私钥位于
`ca/key.pem` 且权限恒为 `0600`（否则 `TLS_CA_KEY_PERMISSIONS`）。目录内出现冲突的
`ca/ca.key` 条目（含悬空符号链接）时立即以 `TLS_CA_KEY_CONFLICT` 中止；当 `ca/ca.crt` 与
`ca/key.pem` 仅存在其一时以 `TLS_CA_INCOMPLETE` 拒收，绝不静默轮换信任根。冲突检查发生在
创建项目目录或写入锁之前。

根路径的祖先目录（例如符号链接形式的 `$HOME` 或 `$MEGA2_DEPLOY_DIR`）会先被解析，再检查
项目目录。从 `secrets/$PROJECT` 向下的符号链接一律拒绝。

本生命周期落地之前的安装会按 umask 默认权限写出 `ca/key.pem`。macOS 自带 LibreSSL 会把该
文件留成 `0644`。再次运行时以 `TLS_CA_KEY_PERMISSIONS` 拒收，因为组或其他用户可读的 CA
私钥可能已经暴露。确认未泄露后执行 `chmod 600 ca/key.pem`，或轮换 CA。dry-run 报告同样的
拒绝，并且不会改写该私钥。

任何签发之前都会核验既有 CA 证书与 `ca/key.pem` 配对（否则 `TLS_CA_KEY_MISMATCH`）。系统会
测量 CA 剩余有效期：不足 `398` 天时输出结构化预警 `TLS_CA_EXPIRY_WARNING`（剩余天数、
所需天数与 CA 路径）并以 `TLS_CA_RENEWAL_BLOCKED` 阻断自动续签；剩余有效期不少于 `398`
天时签发带唯一正序列号的 `397` 天叶证书，先在 `$GATEWAY_DIR/tls-releases/` 校验完整证书对，
再与 `$GATEWAY_DIR/tls/` 做原子交换以完成激活。读取方不会看到缺失的 `tls/` 目录。激活提交
之前，先前版本保留在 `tls-releases/`。`tls/server.crt` 与 `tls/key.pem`（权限 `0600`）是
Nginx 在 `/etc/mega-tls` 挂载的唯一叶证书。激活失败或发布之后失败都会恢复先前证书对，避免
私钥与证书不一致。恢复失败会返回给调用方。向导回滚快照也会恢复 `$GATEWAY_DIR/tls/`。

若 `ca/` 已存在但没有 `ca/ca.crt` 与 `ca/key.pem`，且目录非空，dry-run 与正式模式都以
`TLS_CA_INVALID` 拒绝，并保留其中原有内容。

| 拒绝码 | 含义 |
| --- | --- |
| `TLS_CA_KEY_CONFLICT` | 存在冲突的 `ca/ca.key` 条目。 |
| `TLS_CA_DIR_PERMISSIONS` | 既有 `ca/` 目录权限不是 `0700`。 |
| `TLS_CA_INCOMPLETE` | `ca/ca.crt` 与 `ca/key.pem` 仅存在其一。 |
| `TLS_CA_KEY_PERMISSIONS` | `ca/key.pem` 权限不是 `0600`。 |
| `TLS_CA_KEY_MISMATCH` | CA 证书与 `ca/key.pem` 不配对。 |
| `TLS_CA_RENEWAL_BLOCKED` | CA 剩余有效期低于 398 天（已输出预警）。 |
| `TLS_CA_INVALID` | CA 目录、证书或私钥不可用，包括没有 CA 证书对的非空 `ca/`。 |
| `TLS_CA_CREATE_FAILED` | 创建私有 CA 失败。 |
| `TLS_LEAF_CREATE_FAILED` | 创建、发布或恢复叶证书对失败。 |
| `TLS_ROOT_REQUIRED` | 缺少网关根路径。 |
| `TLS_ROOT_INVALID` | 网关根路径存在但不是目录、为文件系统根目录/锚点（或解析后落至锚点），或包含控制字符/非法 UTF-8。 |
| `TLS_COMMAND_UNKNOWN` | `tls_gateway.py` 子命令缺失或未知。 |
| `TLS_ARGUMENT_INVALID` | `tls_gateway.py` 命令行无效。 |
| `TLS_BIND_ADDRESS_INVALID` | 绑定 IP 缺失或无效。 |
| `TLS_DOMAIN_INVALID` | 可选 DNS 名无效。 |

`tls_gateway.py auto-ca --dry-run` 在 CA 缺失时报告 `would-initialize`，既有 CA 有效时报告
`validated`。`./deploy-local.sh --dry-run` 与 `./deploy-local.sh --print-config --dry-run`
对 external `auto-ca` 项目执行同样的只读校验，stdout 仍是一份 JSON 文档，其中
`auto_ca_status` 为 `would-initialize` 或 `validated`。普通 `--print-config` 保持只读，
不会创建项目密钥目录。安装器中的 `MEGA2_TLS_MODE=auto-ca MEGA2_TLS_DRY_RUN=1` 会在任何
签发或持久化写入 `ca/` 之前停止，并在 stdout 打印相同状态。这些预览路径都不会写入 `ca/`。

```bash
python3 -I -B scripts/deploy_local/py/tls_gateway.py auto-ca \
  --root ~/.mega2/secrets/mega2 --bind 192.0.2.10 --dry-run
```


#### NDJSON v1 事件总线（DL-11）

单一 Python 写者分配从 1 开始且不间断的非布尔整数 `seq`，以及 `schema_version` 1、UTC `ts`、不可变的 `run_id` 和有限数值 `elapsed`。每条记录还要求非空字符串 `phase`、`event`、`status` 和 `message`。`total` 为 JSON 整数或 null；缺少 Content-Length 时为 null，只有 `total` 已知才写 `percent`。`NaN` 和无穷大在 `seq` 前进之前被拒绝。嵌套的 dict 和 list 的值以及映射键都会脱敏；若键脱敏后撞上保留名或已有键，则拒绝写入。字段入队或追加前，每个长度至少为 4 的已登记秘密都会在原文以及每一层百分号解码上匹配，解码层数有上限，到达上限仍未稳定则整段按失败关闭处理。字面 `+` 只在单独的表单视图里当作空格；`%2B` 仍是 `+`，不会变成空格。同一遍处理也会脱敏 `password`/`passwd`/`secret`/`token`/`api_key`/`access_key`/`bearer` 赋值、`https://user:secret@host` 用户信息以及 `postgres://` URL。尚未遇到 `@` 的 URL 用户信息会一直保留到 `@` 到达；秘密的单字符前缀或后缀也会被掩盖，因此分开封存的记录不能拼回原值。在本切片中，短于 4 个字符的 `--secret-file` 值以 `SECRET_TOO_SHORT` 拒绝且不以明文保存；安装器保留自己的凭据规则。归档路径为 `$DEPLOY_DIR/secrets/$PROJECT/deploy-local.log`。`$PROJECT` 来自 `--project`、`--set deployment.project_name` 或已保存的项目，`$DEPLOY_DIR` 接受 `--set deployment.deploy_dir`。符号链接的 `secrets/` 或项目目录会被拒绝；日志文件必须是属主的单链接普通文件，然后才改模式或修复残尾行。目录先创建并 `fchmod` 为 0700，再打开 0600 文件。`--events` 由事件总线处理。`--json` 只在 deploy 或顶层调用时由事件总线处理；`status`、`backup` 等其他子命令保留自己的 `--json`。非交互的 `--mode` 加上恰好一个 `--secret-file`、且没有安装器自有旗标时，会先校验键再探测 Docker，并且只在 Docker 不可达时写入 `secret_resolved` 和 `DOCKER_UNREACHABLE`。`--events` 与 `--config`、`--set` 或其他安装器自有旗标同时出现时，会在写日志之前拒绝。`--print-config` 仍走只读导出。没有 `--dry-run` 的 `--events` 在预检日志写好后仍以退出码 2 拒绝现场部署。现场安装输出尚未接入本切片。

#### 事件通道与 10 Hz 降级（DL-55）

`--events` 和 `--json` 只把 NDJSON v1 写到 stdout，人类可读文本写到 stderr。NDJSON 记录立即写出。人类可读重绘（包括交互式 `tui_spinner`、任务结束时的清行、下一个任务的开始，以及最终的 `close()` 排空）不超过 10 Hz，并且在重绘写出之后才更新截止时间。spinner 的节拍为 100 ms，每个被强制画出的帧都会先等满该间隔的剩余时间，而不会在同一时刻把先前排队的帧一次性刷出。只有 `progress()` 产生、且阶段与种类都相同的连续帧才会合并。普通的 `ok`、`note`、`warn` 和排障行即使事件名相同也会保留。终态、错误和阶段变化帧会保留，并在后续节拍、`flush_ui()` 或按节拍排空的最终 `close()` 中按顺序画出。排空和刷新与写者共用同一把锁，嵌套刷新不会让 `close()` 去索引空帧。排队中的帧没有后台定时器；长时间静默的调用方（例如后续下载卡）必须调用 `flush_ui()` 或 `close()` 才会把它画出来。宽度小于 60 列、`NO_COLOR`、`TERM=dumb` 或非终端时使用纯文本输出。即使终端宽于 60 列，`NO_COLOR` 也会选择这种纯文本 shell 模式。纯文本会去掉 ANSI、CSI（含 `>` 与冒号参数）、OSC、nF（例如 `ESC ( B`）、带结束符的 DCS/SOS/PM/APC、C1 控制，以及 `ESC 0` 到 `ESC ~` 的双字节结尾，包括 `ESC 7`、`ESC 8`、`ESC c`、`ESC =` 和 `ESC >`。没有结束符的 DCS、SOS、PM 或 APC 只去掉双字节引入符，并保留后面的诊断文本。嵌套转义会一直剥到不再剩转义为止。纯文本模式下 shell spinner 不再发送隐藏光标或擦除控制。这些控制序列会在最终秘密检查之前去掉，包括转义把秘密拆开的情况；流式脱敏会扣住不完整的转义，以及仍被转义隔开的秘密前缀，因此显示为 `<redacted>`。短于 8 个字符的已接受秘密值同样被覆盖。最终 stderr 写入失败时仍会关闭私有日志描述符。换行按东亚显示宽度计算，制表符先按当前显示列展开再折行；未设置 `COLUMNS`，或 `COLUMNS` 为 0 或非数字时，测量 stderr 终端宽度，并且不把一个宽字符切成两半。shell 失败尾行从三列栏线之后开始计算。失败任务的日志尾行按替换字符解码，去掉转义后再按终端宽度折行。stderr 和 0600 日志都显示 `<redacted>`。直接执行 `./deploy-local.sh download` 时，只有后续下载适配器标记存在才会重新进入已构建脚本。本切片不调度 `watch` 和 `hub`。没有该标记时，`download` 会落到现有的命令处理。

#### 下载与拉取规划（DL-12）

`sh_10_wizard.sh` 不在本卡片范围内。它仍然用 `curl` 下载 Compose 模板，并仍然在 `docker compose up` 内部拉取镜像。新命令不会替换这条路径。

`./deploy-local.sh download --url <url> --dest <file>` 通过排他锁和私有的同级 `.part` 文件传输。下载结束后锁的 inode 保持不变。`--expected-length` 和 `Content-Length` 都会检查，包括 0。进度事件不包含 URL 用户信息、查询或片段，因此不会出现 `X-Amz-Signature`。每条 `compose.progress` 记录带有 `bytes_per_sec` 和 `current`；缺少 Content-Length 时 `total` 为 null。失败的下载不会改写目标文件，不会改变它的模式或 inode，也不会覆盖事先存在的 `.restore` 旁路文件。正文必须是带有 `services` 映射的 YAML 映射。列表、门户 HTML，或没有 `services` 的映射，会在 `os.replace` 之前被拒绝，原目标文件保持不变。`--events` 把进度记录以 NDJSON 写到 stdout。

`./deploy-local.sh download plan-pull --images <image> --services <image=service> --policy <always|missing|never> --pinned <file> --local <file>` 输出 JSON 计划。`docker compose pull` 收到的是 Compose 服务名，不是镜像引用。`--candidate <file>` 会给计划中的 pull 加上 `-f <file>`，重试时原样重复该 argv。`--platform` 要求本地镜像带有明确的平台证据，才算已经存在。`platform_digest` 只接受 `RepoDigests` 里的 `sha256`，在最后一个斜杠之后解析仓库名，请求平台时要求 `Os` 和 `Architecture`，并拒绝单独的镜像 `Id` 或有歧义的摘要。摘要选择发生在拉取计划之前。没有 `--policy` 的旧 Compose 会保留已存在的本地镜像。策略 `never` 会保留已核实的本地镜像，否则拒绝该计划，并且不会发出 `pull --policy never`。

只有每张镜像都有真实的 `sha256:` 摘要、`drift` 明确为 false、并且本地已经存在时，才会省略 pull，并让 `up_argv` 带上 `--pull never`。缺失或非法的 pin、发生漂移的 pin，或本地不存在的镜像，仍然 pull。辅助函数对服务 pull 重试 3 次，且从不删除容器。向导不调用该辅助函数，也不读取 `up_argv`。

#### 钉定生命周期启动（DL-126）

`./deploy-local.sh download up` 接受与 `plan-pull` 相同的选项，并且是唯一会执行该计划的命令。`plan-pull` 仍然只输出 JSON，从不运行 Docker，也不接受 `--execute`。`--help-text`、`--platform` 和 `--candidate` 这两个命令都接受。下载进度、有界重试、摘要优先的 `@sha256` 候选 compose，以及旧版 Compose 回退，仍按上文执行：候选服务镜像可以钉成 `@sha256:<digest>`，`compose pull` 仍然接收服务名，没有 `--policy` 的 Compose 会省略 `--policy` 和 `--platform`。

生命周期启动前会核对镜像集合、`--services` 映射，以及在设置 `--candidate` 时候选文件中的每个服务和 `depends_on` 依赖是否描述同一个项目。本地 JSON 若是字符串则拒绝。匹配的 pin 只有在本地记录带有与 pin 相同的 `sha256` 摘要时，才以 `--pull never` 启动；本地摘要不同，或可变标签没有本地摘要，都会在运行 Compose 之前拒绝。全部镜像都匹配时，`download up` 不执行任何 pull，并运行 `docker compose up -d --pull never`。

`--policy never` 会保留已存在的本地镜像，否则拒绝缺失镜像，然后运行 `up -d --pull never`，因此服务级 `pull_policy: always` 也不能访问镜像仓库。混合集合、保留的本地镜像，或其他非旁路启动，只 pull 需要的服务，然后运行 `up -d --pull missing`。全局 `--pull never` 旁路只留给全部匹配的 pin 集合。`up` 上的 `--pull` 覆盖服务拉取策略。未提供 `--candidate` 时，命令作用于当前目录中的 Compose 项目，并且不附加 `-p` 或 `--project-directory`。Docker 的 stdout 会重定向到 stderr，因此 stdout 上的 JSON 结果仍可解析。交互式 `sh_10_wizard.sh` 安装器不在本写集内。
