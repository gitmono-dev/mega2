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

在本仓执行 `./deploy-local.sh ./macos-orbstack-megaui-compose.yml`。Linux 使用 `./linux-megaui-compose.yml`，纯存储使用同平台的 `*-storage-only-compose.yml`。无参数启动可以交互选择并下载对应配置。启动时可选择简体中文或 English。设置 `MEGA2_DEPLOY_LANG=zh` 或 `en` 可跳过语言菜单。方向键或数字可选择，回车确认，菜单中按 `q` 退出。输入有误时会在原位提示并重新输入。安装阶段逐项显示进度，完整输出写入 `~/.mega2/logs/deploy-local-<时间>.log`（设置 `MEGA2_DEPLOY_DIR` 时位于该目录的 `logs/` 下），失败时显示日志末尾。终端不足 60 列、`TERM=dumb` 或非交互终端时改为逐行输出；设置 `NO_COLOR` 可关闭颜色。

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

`MEGA2_DEPLOY_DIR` 指定 `$DEPLOY_DIR`。用 `./deploy-local.sh --set deployment.project_name="$PROJECT" --print-config` 核对 `paths.secrets_dir`（非 `--dry-run` 的 `--print-config` 仅在同时传入 `--secret-file` / `--secret-fd` 时才会以 `0700` 确保创建 `$DEPLOY_DIR/secrets/$PROJECT/`，并在需要创建目录时拒绝空 `paths.secrets_dir`；普通 `--print-config`、`--dry-run` 与 `config show` 保持严格只读）。首次安装为每个未指定的凭据独立生成 32 字节随机数。在 `$DEPLOY_DIR/secrets/$PROJECT/`（`0700`）内，每个服务只读取自己的 `0600` 文件。请备份整个目录并限制访问。CLI 的 `--print-config` / `config show` 输出统一将秘密值（包括 `database.password`、`secrets.*` 与 `database.external_*_url`）脱敏为 `"<redacted>"`（其中 `secrets.*` 键名中的下划线在 JSON 序列化时转义为 `\u005f`，例如 `"secrets.rustfs\u005fsecret\u005fkey"`，标准 JSON 解析器可无损还原键名，同时避免在纯文本检查中与模板默认值子串碰撞），交互安装摘要面板同样将默认测试账号的密码与 HTTP 令牌脱敏为 `"<redacted>"` 并保留私有 `test-account.json` 文件路径。独立执行 `./deploy-local.sh --secret-file database.password=/private/pg` 只校验属主私有的 `0600` 凭据文件并提交 `--unset`，不会启动 Docker 或初始化 `$DEPLOY_DIR/secrets/$PROJECT/`；交互安装（`./deploy-local.sh`）在安装锁保护下生成 `$DEPLOY_DIR/secrets/$PROJECT/`（或沿用既有受管 `*.env` 文件）。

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


### 项目凭据与服务隔离

`MEGA2_DEPLOY_DIR` 指定 `$DEPLOY_DIR`。用 `./deploy-local.sh --set deployment.project_name="$PROJECT" --print-config` 核对 `paths.secrets_dir`（非 `--dry-run` 的 `--print-config` 仅在同时传入 `--secret-file` / `--secret-fd` 时才会以 `0700` 确保创建 `$DEPLOY_DIR/secrets/$PROJECT/`，并在此时拒绝空值或偏离 `$DEPLOY_DIR/secrets/$PROJECT/` 的 `paths.secrets_dir`；普通 `--print-config`、`--dry-run` 与 `config show` 保持严格只读）。首次安装为每个未指定的凭据独立生成 32 字节随机数。在 `$DEPLOY_DIR/secrets/$PROJECT/`（`0700`）内，每个服务只读取自己的 `0600` 文件。请备份整个目录并限制访问。CLI 的 `--print-config` / `config show` 输出统一将秘密值（包括 `database.password`、`secrets.*` 与 `database.external_*_url`）脱敏为 `"<redacted>"`，交互安装摘要面板同样将默认测试账号的密码与 HTTP 令牌脱敏为 `"<redacted>"` 并保留私有 `test-account.json` 文件路径。独立执行 `./deploy-local.sh --secret-file database.password=/private/pg` 只校验属主私有的 `0600` 凭据文件并提交 `--unset`，不会启动 Docker 或初始化 `$DEPLOY_DIR/secrets/$PROJECT/`；交互安装（`./deploy-local.sh`）在安装锁保护下生成 `$DEPLOY_DIR/secrets/$PROJECT/`（或沿用既有受管 `*.env` 文件）。

使用 Docker Compose v2.30+（支持 `env_file` 的 `format: raw`）。只加载生成的 `deploy-local.compose.yml`。叠加原模板会让显式 `environment` 中的旧默认值覆盖私密配置。PostgreSQL 口令只在构造 DSN 时进行一次 URI 编码，例如 `$%@` 变成 `%24%25%40`。控制字符在写入前即被拒绝。RustFS 和 S3 客户端使用原始密钥。Redis、Nginx 和 RustFS 均收不到 PG 口令。当宿主机或模板残留绑定目录中已有数据时（例如包含 `PG_VERSION` 的 PostgreSQL 数据目录或非空 RustFS 绑定目录）：若 `$DEPLOY_DIR/secrets/$PROJECT/` 下已保存完整的绑定卷凭据键集且 DSN 一致，则允许受管的 `keep` 复用（若已保存键集缺失或不完整则以 `UNMANAGED_VOLUME` 失败关闭，DSN 不一致则以 `CREDENTIAL_CONFLICT` 拒绝，对非空未纳管绑定目录执行 `create` 亦以 `UNMANAGED_VOLUME` 拒绝）；而 `wipe` 会始终拒绝残留的非空绑定目录（`UNMANAGED_VOLUME`），因为 `docker compose down -v` 不会清空宿主机绑定目录——请停止并找回原凭据，或先显式清理该绑定目录再全新安装。此外，外部卷（`external: true`，例如来自 `EXTRA_COMPOSE_FILE` 或覆写文件）同样不会被 `docker compose down -v` 删除，因此 `wipe` 会以 `UNMANAGED_VOLUME` 拒绝，全新 `create` 也会将其视为既有数据（需先移除该外部卷或保留并核对原凭据）。若未纳管的非空 Docker 具名卷包含数据，应停止并核对原凭据，或确认 `wipe` 先对所有既有在线凭据文件（含 `website-db-init.env`）完成预检、在删卷前私有暂存并校验完整候选生成、执行 `docker compose down -v` 删除具名卷并校验无残留后再原子发布已校验凭据与退场旧服务文件（出错或 `INT`/`TERM` 中断时回滚覆盖 `FINAL_COMPOSE_FILE`、`tls/` 与本次新建的 `ca`/`gateway-*` 发布目录同时保留既有 CA/版本，并解除未引用 `tls-releases/<id>/` 叶证书目录的预留以便在下次成功执行 `prune-releases` 时清理；若回滚未完全成功，则在 `TMP_DIR` 清理范围之外保留经校验的私密恢复备份——优先转移至 `$STATE_DIR/.dl07-recovery.*`，转移失败时保留原 `dl07-bak.*` 目录）；在凭据辅助函数（`ensure_project_secrets`）层面，从 `storage-only` 升级到 `megaui` 会生成新增 Web 凭据并保留绑定卷的 PG 与 RustFS 防护（交互向导本身会对既有项目保持 `STACK_MODE_MISMATCH` 模式隔离校验）。切勿删除秘密目录。

### 纳管历史卷

默认续跑与 `keep` 都保留已生效的凭据，且代际完成标记可防止部分 `.env` 写入中断或凭据回滚失败后在重试时绕过历史冲突检查。首次纳管时保留历史基础 Compose 模板、`deploy-local.compose.yml`、`gateway.json`、`test-account.json` 与随机密钥文件（`rustfs-secret`、`rustfs-access`、`postgres-password`、`admin-token`、`auth-secret`、`collab-token`、`mail-token`、`push-token`）。写入 `0600` 分服务 `.env` 文件前，安装器比对解析后的有效来源（若 Compose `environment` 提供了与已验证网站凭据冲突的值则拒绝，对基础模板 `env_file` 越界路径、非 `.env` 文件名或组/其他用户可写文件以 `UNSAFE_CREDENTIAL_FILE` 拒绝，对非 raw `env_file` 中的引号或 `$` 值以 `UNSUPPORTED_LEGACY_FORMAT` 拒绝），通过非回环连接向运行中的 PostgreSQL 发起只读登录并校验 `pg_hba_file_rules` 为口令认证（拒绝回环 `trust` 与不确定规则，包括未验证的 `hostssl`/`hostnossl`/`hostgssenc`/`hostnogssenc` 条目），在不修改持久客户端别名的前提下使用所采 `(access, secret)` 密钥对向项目 RustFS 端点鉴权，并核对适用的容器与辅助凭据（`push-token` 与 `test-account.json`，首次纳管 `megaui` 且存在 `test-account.json` 时要求具备完整的 `username`/`email`/`password`/`http_token` 记录，并在 `BEGIN READ ONLY` PostgreSQL 查询中校验 `megaui` 库 `user`/`account` 表的 scrypt `password` 与 `mega2` 库 `access_token` 表的未过期有效 `http_token` 均解析为同一个未被封禁的用户——优先取 `name`，否则取邮箱 `@` 前的本地部分——且拒绝被多个用户共享的令牌并报 `LEGACY_AUTH_UNPROVEN`，确保零持久写入且不创建登录会话）。所有已保存的 `.env`、内联 Compose、`gateway.json` 与运行时 DSN 都必须指向各服务各自的目标数据库（`mega2`、`megaui` 或 `postgres`）及预期端口（回环地址使用已发布的 Postgres 端口，`postgres` 主机使用 `5432`），否则一律以 `CREDENTIAL_CONFLICT` 失败关闭。缺项（`LEGACY_CREDENTIAL_MISSING`）、基线歧义、冲突（`CREDENTIAL_CONFLICT`）或探测失败（`LEGACY_AUTH_UNPROVEN`，包括首次纳管 `megaui` 时残缺的 `test-account.json` 记录或未通过口令/鉴权验证的 `pg_hba_file_rules` / RustFS / `test-account.json` 探测）均中止；请恢复可信文件与原服务后再试。`wipe` 不会删除宿主目录数据，也不能证明宿主目录或外部卷为空。顶层 `./deploy-local.sh` 已通过 `app.py` 接入 `--non-interactive --dry-run`（当 `paths.secrets_dir` 或历史部署状态存在时以只读模式执行历史凭据纳管探测且对 `secrets/` 零写入，同时不阻断无历史产物的纯净 `--dry-run` 预览）以及 `--non-interactive --regenerate-secrets`（独立调用 `python3 -I -B scripts/deploy_local/py/secrets_mgr.py` 亦可用于 `--regenerate-secrets`、中断 WAL 恢复、`--dry-run` 与 `--print-config`；非 dry-run 的 `--regenerate-secrets` 缺少 `--non-interactive` 时以 `NON_INTERACTIVE_REQUIRED` 拒绝，而在 `--config`、`deploy-state.json` 或环境变量中设置 `deployment.regenerate_secrets=true` 却未传入 `--regenerate-secrets` 时以 `CLI_FLAG_REQUIRED` 拒绝）。两者均会在创建目录或 `install.lock` 前以 `CONFLICTING_ARGUMENT`（退出码 `2`）拒绝相互矛盾的 dry-run 参数（无论 `--dry-run` 与 `--set deployment.dry_run=false` 谁前谁后）以及 `--regenerate-secrets` 与 `--set deployment.regenerate_secrets=false` 混用；顶层 `./deploy-local.sh`（`app.py`）还会以 `CONFLICTING_ARGUMENT`（退出码 `2`）拒绝 `wipe` 与 `--regenerate-secrets` 混用及 `--regenerate-secrets` 与 `--unset deployment.regenerate_secrets` 混用，而独立调用 `secrets_mgr.py` 对不受支持的 `wipe` 子命令或 `--unset` 标志则返回 `UNKNOWN_ARGUMENT`（退出码 `2`），且两者在 `--dry-run` 与普通 `--print-config` 时均不创建项目目录（非 `--dry-run` 的 `--print-config` 仅在同时传入 `--secret-file` 或 `--secret-fd` 时按上文说明以 `0700` 创建 `$DEPLOY_DIR/secrets/$PROJECT/`）。若全新安装（无数据卷、容器、绑定数据与历史产物）在发布凭据途中被强杀并遗留未完成的 `.generation.json`，安装器会在重试时将其视为可丢弃并重新暂存；若安装或 `keep` 续跑在 `commit-staged` 与 `finalize-staged` 之间中断并使 `.generation.json` 处于 `"complete": false` 与 `"publication_pending": true` 状态，当规范的 `deploy-local.compose.yml` 已存在时，后续受管 `keep` 重试会通过 `finalize-staged` 完成恢复而不重新探测或将其标记为已纳管（在 `push-token` 的 SHA-256 摘要记录于 `managed_push_token_sha256`、且 `rustfs-secret`/`admin-token`/`auth-secret`/`collab-token`/`mail-token` 的 SHA-256 摘要记录于 `managed_gateway_keys_sha256` 并核验未变更的普通文件时允许恢复，同时拒绝或要求重新纳管未记录、已修改或符号链接化的网关密钥文件与其他历史文件，并通过 `pending_env_sha256` 拒绝活跃 `.env` 文件的字节漂移），而尚未写入规范 `deploy-local.compose.yml` 的首次纳管中断或写前中断仍保持未完成并需重新校验可信历史来源；对于受未完成 `.generation.json` 阻塞的目录，仅在明确确认零保留数据后才可删除 `.generation.json` 恢复。`paths.secrets_dir` 必须始终与派生的 `$DEPLOY_DIR/secrets/$PROJECT` 路径一致：任何不匹配的覆写均会在包括 `--print-config`、`config show` 与 `--dry-run` 在内的所有 `app.py` 命令中以 `UNSAFE_PATH`（退出码 `2`）失败关闭（如保存状态中存在历史自定义值，请先执行 `--unset paths.secrets_dir` 清除）。非 dry-run 的 `--regenerate-secrets` 默认项目选择必须能访问 Docker 容器/卷清单，并在 Docker 清单探测失败时以 `PROBE_FAILED` 失败关闭；`--regenerate-secrets` 会结合已保存的 `deploy-state.json` 存储路径与 CLI/环境变量一起解析有效存储（若同时对已持久化在 `deploy-state.json` 中的键传入 `--unset` 与 `--regenerate-secrets`，会在任何探测或写入前以 `CONFLICTING_ARGUMENT` 退出码 `2` 拒绝——请先单独执行 `--unset`），在 `install.lock` 锁内同时校验先前的与候选的有效存储（包括带 `driver`/`driver_opts` 绑定设备的具名卷），并在离线重建时要求仅存在可重建空卷（存在非空具名卷或非 `PGDATA` 宿主绑定等保留数据时返回 `ROTATION_REQUIRED` 拒绝；若在没有已保存状态、`deploy-local.compose.yml` 或此前模式模板的情况下跨模式重新生成，同样会以 `ROTATION_REQUIRED` 失败关闭；若针对运行中的非空宿主绑定 `PGDATA` 或外置 PostgreSQL，则由[在线实库换密](#保留数据时的-postgresql-换密)流程处理），在 `megaui` 模式下从已保存 `megaui-next.env`、`deploy-local.compose.yml` 与 `gateway.json` 解析并保留非随机 `WEB_SECRETS` 以及用户自定义的非秘密服务字段和无关 Compose 覆写（将用户覆写与此前模式的模板渲染结果区分开来，使跨模式重新生成既不泄漏此前模式默认值也不误报冲突，同时在存在冲突、无法无损保留的覆写或 Compose `extends`、`include` 与 YAML `<<` 合并键时在替换 `deploy-local.compose.yml` 前以 `CREDENTIAL_CONFLICT` 或 `UNSUPPORTED_LEGACY_FORMAT` 失败关闭），在 `storage-only` 离线重建模式下原子清理过时的 MegaUI `.env` 文件与此前模式 Compose 默认项，并在换密提交时原子清洗仍含服务凭据的历史 JSON 格式 `gateway.json`（保留无关网关元数据，对无法无损清洗的非 JSON 含凭据 `gateway.json` 以 `UNSUPPORTED_LEGACY_FORMAT` 拒绝，且若回滚失败则保留标记为未完成的 `ROLLBACK_FAILED` `.generation.json` 记录）。非 dry-run `--regenerate-secrets` 成功提交时，还会在同一受回滚保护的发布事务内原子清理已被取代的历史随机密钥文件（`postgres-password`、`rustfs-access`、`rustfs-secret`、`admin-token`、`auth-secret`、`collab-token` 与 `mail-token`；`storage-only` 模式下若存在 `push-token` 则一并轮换），确保磁盘不再遗留旧值密钥文件导致 `CREDENTIAL_CONFLICT`，从而使后续中断的 `keep` 续跑可通过 `finalize-staged` 平滑恢复。已完成的 `external` `storage-only` 代际还会持久化 `persistent_push_token_sha256`（并检查引用 `/run/secrets/mega2-push-token` 的既有网关/Compose 挂载），在 `keep` 时于网关生成前拒绝缺失或摘要不匹配的 `push-token`，而绝不静默替换。

### 保留数据时的 PostgreSQL 换密

非空 `PGDATA` 不会因修改 `POSTGRES_PASSWORD` 而换密。请安排维护窗口，保留原项目、模式和路径。在线实库轮换（`--regenerate-secrets`）期间 PostgreSQL 必须处于运行状态且强制口令认证（非 `trust`），本流程仅适用于保留的宿主绑定 `PGDATA`（精确匹配容器 `PGDATA` 路径，遵循显式 `PGDATA` 环境变量及 PostgreSQL 18+ 默认 `/var/lib/postgresql/<major>/docker` 路径与嵌套挂载、不让父级绑定挂载或具名卷遮蔽子级挂载——对于无显式 `PGDATA` 的无版本号镜像标签如 `postgres:alpine`，在线轮换会在选择最长匹配挂载前先从单个运行中项目容器的 `Config.Env` 或镜像标签回退解析 `PGDATA`，若容器离线则以 `ROTATION_REQUIRED` 拒绝——且仅检查父级绑定下解析后的 `PGDATA` 子目录）或外置 PostgreSQL（非空具名卷或保留的非 `PGDATA` 宿主绑定以 `ROTATION_REQUIRED` 中止，除非同时正在对保留的 `PGDATA` 宿主绑定执行在线轮换）。本地轮换前与恢复阶段均会校验所有必需服务消费文件（`postgres.env`、`mega2.env`，以及 `megaui` 模式下的 `megaui-next.env` 与 `website-db-init.env`）均存在且一致，每个命中的已保存消费 DSN（`mega2.env`、`megaui-next.env`、`megaui-collab.env`、`website-db-init.env`）均不含冲突的 `user`/`password`/`passfile` 或 libpq 路由覆盖（`hostaddr`/`host`/`port`/`service`）查询参数（`INVALID_PG_ADDRESS`），且每个待发布的序列化 `.env` 文件大小均不超过 `1,048,576` 字节上限（`UNSAFE_CREDENTIAL_FILE`）；在线轮换还要求生效的 Compose 消费者配置（`deploy-local.compose.yml` 与 `gateway.json`）通过受控 `.env` 文件而非内联 `environment` 覆盖或不受支持的 YAML 语法读取已轮换的数据库凭据（否则在执行 `ALTER` 前以及恢复清理 WAL 前即以 `CREDENTIAL_CONFLICT` 或 `UNSUPPORTED_LEGACY_FORMAT` 拒绝；若尚未生成 `secrets-rotation.pending.json`，可先重跑常规安装流程重新生成规范的 `deploy-local.compose.yml` / `gateway.json` 再执行轮换（若此前安装或 `keep` 在发布中途停止而使 `--regenerate-secrets` 报 `UNMANAGED_VOLUME`，也请先不带 `--regenerate-secrets` 重跑常规安装完成发布后再执行轮换）；但若 WAL 已存在——常规向导因待决 WAL 锁闭而拦截——切勿调用常规向导，务必保留该待决日志并针对同一项目与存储将 `deploy-local.compose.yml` / `gateway.json` 恢复为规范受控 `.env` 引用后再重跑恢复）；若项目仍保留 `postgres.env`，则禁止以回环外置目标方式拆分本地代际。若缺失 `postgres.env` 但存在已保存的业务 DSN（包括回环或外置端点），首次轮换必须通过 `--secret-file` 显式传入目标业务 DSN，禁止按文件顺序静默选库或离线覆盖。外置 PostgreSQL 目标须以英文（`lc_messages` 为 `C`/`en_US.utf8`）或受支持的语言区域报告认证失败，以便安装器将密码拒绝与传输故障（`PROBE_FAILED`）准确区分。首次轮换在写入 `secrets-rotation.pending.json` 或执行 `ALTER ROLE` 前，会先校验连通性、旧口令登录、口令认证拦截、运行容器实际 `PGDATA`/挂载一致性（本地轮换）及可选外置管理连接。显式换密先同步 `0600` 的 `secrets-rotation.pending.json`（其中 `stage` 固定记录为 `'pre-alter'` 模式标记，恢复阶段仅通过探测 `pending_new_secret` 区分提交前与提交后）及其父目录，再执行带客户端 SCRAM-SHA-256 校验器的 `ALTER ROLE`（不在 SQL 文本中发送明文口令）。通过需要口令校验的新口令直连成功后（区分认证拒绝与结果不明的传输错误；后者保留待决记录并停止而不重发 `ALTER`），安装器逐个原子替换服务文件（并在恢复期间保留纳管标记），最后删除待决记录。`--dry-run` 与 `--print-config` 均对所有秘密值脱敏，不写待决记录也不改口令（且不允许通过 `--set deployment.dry_run=false` 取消演练；缺少选项值而紧跟另一开关参数时会在建目录前立即拒绝）。对于保留的 macOS OrbStack（`postgres:5432`）或自定义端口的 Linux 项目，`secrets_mgr.py` 会从 `deploy-local.compose.yml` 解析生效端点（若宿主网络消费者 DSN 端口与 PostgreSQL 发布的宿主机端口不一致，会在 `ALTER` 前以 `CREDENTIAL_CONFLICT` 拒绝，并在恢复时保留待决 WAL）；如需显式指定或校验目标配置，可使用 `--set deployment.platform=macos|linux`、`--set ports.postgres=<port>` 或 `--set compose.file=<path>` 覆盖参数。顶层 `./deploy-local.sh --non-interactive --regenerate-secrets` 通过 `app.py` 接入首次换密（无仓库检出的单脚本 / 管道模式请同时附加 `--set deployment.resume_secrets_rotation=true` 安全恢复未决日志：在 `install.lock` 下仅恢复待决 WAL 而不开启新一轮换密，若并发进程已清理 WAL 且代际完整则直接无操作退出，绝不生成第三套口令），而独立调用 `secrets_mgr.py` 在仓库根目录还支持省略 `--regenerate-secrets` 恢复中断的待决轮换（若并发调用者在获取 `install.lock` 前发现其他恢复进程已移除 `secrets-rotation.pending.json`，或重跑恢复命令时本地或外置代际已完整且 WAL 已清理，则仅恢复调用将无操作正常退出，绝不生成第三套口令或重发 `ALTER ROLE`）；请在仓库根目录执行：

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" --regenerate-secrets
```

对于外置 PostgreSQL，请从仓库根目录通过 `0600` 的 `--secret-file` 传入目标业务 DSN（以及可选的具有 `CREATEROLE` 或超级用户权限的管理 DSN），以便仅轮换匹配 `(role, host:port)` 的目标：

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" --regenerate-secrets \
  --secret-file database.external_mega2_url=/private/external-mega2-dsn \
  --secret-file database.external_admin_url=/private/external-admin-dsn
```

提交后若发生中断，请保留待决文件并在仓库根目录以相同的 `-p "$PROJECT"`、`--mode "$MODE"`、`MEGA2_DEPLOY_DIR` 与外置 `--secret-file` 参数（若此前使用；仓库检出恢复省略 `--regenerate-secrets`，单脚本/管道模式则执行 `./deploy-local.sh --non-interactive --regenerate-secrets --set deployment.resume_secrets_rotation=true --set deployment.project_name="$PROJECT" --mode "$MODE"` 并沿用相同的 `MEGA2_DEPLOY_DIR` 与外置 `--secret-file` 参数）重新执行上述对应的恢复命令。若提交前中断后的重试发现待决口令与旧业务口令均不可用（例如外部维护窗口已改密），恢复阶段会以 `CREDENTIAL_CONFLICT` 中止而不重发 `ALTER`（并在重试前复核外置管理连接）。确认待决记录已删除后再用新配置重建客户端，并在后续部署前将调用方持有的业务 DSN 与已发布的 `mega2.env` 安全同步。不要打印待决记录或将后端重置为旧口令。

### 外置 PostgreSQL 连接

在安装器主机上准备 `psql`（缺失 `psql` 可执行文件会在创建任何项目文件前以 `PSQL_NOT_FOUND` 失败关闭）。使用 `--non-interactive --set database.mode=external`。每个 DSN 通过单独的 `--secret-file` 提供，保留已有查询参数和百分号编码（仅接受以下 libpq 查询键：`sslmode`、`sslrootcert`、`sslcert`、`sslkey`、`application_name`、`connect_timeout`、`channel_binding`、`target_session_attrs`；不支持的键会以 `INVALID_EXTERNAL_DSN` 失败关闭）。`database.sslmode`（`disable`、`allow`、`prefer`、`require`、`verify-ca` 或 `verify-full`）仅在 URI 未指定 `sslmode` 时补充，且即使 URI 已含 `sslmode` 也会校验该参数值。所有 URL 都标为 `secret=True`。`database.external_admin_url` 标记为 `required_external=True`，并在 schema 层对所有形态（含 `storage-only`）强制校验（缺失时以 `EXTERNAL_PG_MISSING_ADMIN_URL` 失败关闭）。对已持久化的外置安装（`deploy-state.json` 中 `database.mode=external` 且不存在 `postgres.env`），`wipe`、`--regenerate-secrets`、待决 WAL 恢复以及非 `--dry-run` 的 `config show` 无需重新传入 `database.external_admin_url`（而 `--print-config`、`--dry-run`、重新安装配置以及经由管理身份的轮换仍需提供该项）。外置模式从启动图中移除内置 `postgres` 及其依赖和仅由被移除服务独占的顶层卷（若被移除服务与存活服务存在共享物理卷归属歧义则拒绝发布），不创建本地数据库口令。

| 配置项 | 用途 |
|---|---|
| `database.external_mega2_url`、`database.external_views_url` | 必填的业务库与可选的独立视图库 |
| `database.external_admin_url`、`database.external_export_url` | 所有模式都必须提供控制及还原身份，包括 `storage-only`。导出身份可选，默认使用控制身份 |
| `database.external_megaui_url`、`database.external_migrator_url` | 网站业务身份（`megaui` 模式必填）与迁库身份（仅 `megaui` 且 `database.external_prebuilt=false` 时必填；`database.external_prebuilt=true` 时省略） |
| `database.external_db_init_admin_url` | 当 `database.external_prebuilt=false` 时仅供 `website-db-init` 建库。若网站目标库尚未创建，预检会通过此身份查询 `pg_database` 确认其不存在，以便 `website-db-init` 创建并迁移；当数据库已由运维预建并迁移时，设置 `--set database.external_prebuilt=true` 以省略 `website-db-init`（及 `database.external_migrator_url`）并直接探测各业务目标库；在预建库模式下，安装器不会执行任何 MegaUI Schema 迁移（无论首次安装还是后续镜像升级），因此必须由运维预先建库并完成迁移 |
| `database.external_mega2_migrator_url`、`database.external_object_owner_role` | 引擎迁库时使用的专用 DSN（提供时会写入 `mega2-migrator.env` 以向前兼容自定义包含 `mega2-migrator` 服务的 Compose 模板，未提供时在重装中清理；当有效 Compose 编排声明了 `mega2-migrator` 服务时该项为必填项，并在 `--print-config`、`--dry-run` 与安装中以 `EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL` 强制校验，且在 `--dry-run` 阶段执行探测；预检要求 `CONNECTION LIMIT` 为 `-1` 或 `>= 4`，否则以 `EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW` 拒绝）与可选的网站对象属主角色名 |

```bash
./deploy-local.sh --non-interactive --set deployment.project_name="$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control" --print-config
```

顶层 `./deploy-local.sh --non-interactive --set database.mode=external ...`（`app.py`）与独立 `secrets_mgr.py` 均已完整接入非交互式外置 PostgreSQL 部署（在 schema 层校验 `EXTERNAL_PG_MISSING_ADMIN_URL`，通过 `psql` 探测 `admin`、可选 `export` 与各业务目标库，基于显式项目名与完整被移除服务集合校验 Compose 服务集合、卷归属与存储占用，清理已确认属于当前项目的被排除服务容器，应用镜像/拉取/端口/绑定覆盖并拒绝尚不支持的 `access.scope=external` 网关覆盖，生成剥离内置库且不含本地 `POSTGRES_PASSWORD` 的 Compose，并执行 `docker compose up -d --wait`）；普通 `--print-config` 会校验外置计划与 DSN 配置并输出脱敏结果而不读取 `secrets/` 保留状态；`--dry-run`（以及组合使用 `--print-config --dry-run`）会在全新或保留状态上执行只读外置计划、凭据与保留状态预检而不触发本地主机假冲突（需要可访问的 Docker 守护进程执行 `docker volume ls` 检查现存卷，不可达时以 `DOCKER_UNAVAILABLE` 失败关闭；若项目在 `--dry-run` 或轮换/恢复期间仍存在本地 `postgres.env`、未完成凭据轮换 WAL、未解决的活跃发布日志或未完成安装状态，会以 `EXTERNAL_PG_STATE_CONFLICT` / `UNMANAGED_VOLUME` 失败关闭（其中已完整提交的 `.install-publish.pending.json` 日志会干净对账放行，畸形 `.install-publish.pending.json` 记录会以 `INVALID_PUBLISH_RECORD` 拒绝，而在真实外置部署执行期间合法发布日志会在 `install.lock` 锁内完成对账或回滚），且交互向导 `apply_stack` 对 `database.mode=external` 以 `DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED` 失败关闭）：

```bash
export MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
./deploy-local.sh --non-interactive --set deployment.project_name="$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control"
# 或直接调用 standalone secrets_mgr.py：
python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode storage-only \
  --set database.mode=external --secret-file database.external_mega2_url="$PRIVATE/app" \
  --secret-file database.external_admin_url="$PRIVATE/control"
```

业务连接只探测各自目标库（`external_prebuilt=false` 且 `megaui` 目标库尚不存在时由 `website-db-init` 负责首次建库）。所有启用的库必须位于同一实例。

> 非预建库 `website-db-init` 命令说明：在 `megaui` 模式且 `database.external_prebuilt=false` 时，`website-db-init` 必须使用内置标准迁移入口命令（在 `--dry-run` 与真实安装阶段均会以 `INVALID_WEBSITE_DB_INIT_COMMAND` 拒绝自定义的 `website-db-init` 命令）。

> 外置模式生命周期说明：非交互式 `database.mode=external` 部署在发布 Compose 后直接通过 `docker compose up -d --wait` 启动服务并结束流程，不会执行本地交互向导 `apply_stack` 的启动后钩子（包括清理本地遗留 `website-next` 容器、测试账号与 Cedar 权限初始化，以及 `MEGA2_DEPLOY_PULL_POLICY` 拉取策略预检）。

### 外置 PostgreSQL 角色与写前预检

业务登录与任何独立于已配置控制及迁库身份且具备 `LOGIN` 能力的 `database.external_object_owner_role` 或既有网站对象属主共同组成 `$managed_roles`。业务登录不得与 `$control_and_migrator_roles` 中的管理、导出、初始化与迁库角色重叠。请先拆分共享角色。使用非超级用户。管理身份须拥有已存在的受管库，并持有 `CREATEROLE` 及对每个受管角色无条件的仅管理授权（`ADMIN OPTION` 且关闭继承，即 `NOINHERIT` / `INHERIT FALSE`，无论是否关联其他库）。`$control_and_migrator_roles` 中的所有角色都需对每个已存在的受管库直接授予 `CONNECT`（按 `aclexplode` 非零 `grantee` 角色 OID 校验，并将 `grantee = 0` 的 SQL `PUBLIC` 拆分为独立布尔字段，即使存在同名角色 `"PUBLIC"` 也不会绕过逐角色核验）。拒绝 SQL `PUBLIC` 与其他第三方的连接授权。业务角色须能在已存在受管库的目标 schema 中执行 `CREATE`，该 schema 为 `public`；此外，当 `database.external_prebuilt=false` 且网站目标库已存在时，网站迁库身份还必须持有该目标库级 `CREATE` 权限（`EXTERNAL_PG_DB_CREATE_REQUIRED`，供 `drizzle-kit migrate` 初始化 `drizzle` schema），`megaui` 登录身份、网站迁库身份及可选的 `database.external_object_owner_role` 均须对 `public` schema 同时持有 `USAGE` 与 `CREATE` 权限（`EXTERNAL_PG_SCHEMA_PRIV_REQUIRED`，预检阶段即拦截于发布前，并在容器启动时连同 `megaui` 登录身份的有效 `CONNECT` 一并复核），且 DBA 须为 `megaui` 登录身份授予对迁库身份及可选/推断属主所建表与序列的 DML 权限（通过 `ALTER DEFAULT PRIVILEGES` 授予表 `SELECT, INSERT, UPDATE, DELETE` 与序列 `USAGE, SELECT`——预检阶段按 `EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED` 强制核验——并对既有对象补授）。每个已存在的受管库还须包含 `public` schema，其中的全部对象属主均须为非超级用户。在 `database.external_prebuilt=false` 模式下（网站迁库身份生效；`external_prebuilt=true` 省略网站迁库身份并跳过属主推断及属主可达性校验），会在查询 `pg_roles` 后对既有网站对象属主与显式指定的 `database.external_object_owner_role` 进行分类：独立的 `LOGIN` 属主归入 `$managed_roles`（纳入 `REVOKE CONNECT ... FROM PUBLIC, <managed_roles>` 封连、排空踢除、管理员 `ADMIN OPTION` + `NOINHERIT` 核验以及无关库 B 隔离检查），而 `NOLOGIN` 属主或与已配置控制/迁库身份同名的属主则归入 `$control_and_migrator_roles`（须对所有已存在受管库直接持有 `CONNECT`，仅当未用作已配置 DSN 登录身份时允许关闭 `LOGIN`）；无论哪种归类，属主均须与业务 DSN 登录角色互斥，且必须由网站迁库角色直接持有或经零或多跳有效继承（`INHERIT=true`）到达——仅依赖 `SET ROLE` 的链路会被拒绝，因 Drizzle 迁库会话不会自动切换角色。注意：在 `database.external_prebuilt=false` 模式下，若将 `database.external_mega2_url` 与 `database.external_megaui_url` 指向同一个库，该库内全部对象属主（包括 `mega2` 建表后的引擎表属主）都会被归入 `$managed_roles` 或 `$control_and_migrator_roles`，导致后续重跑报 `EXTERNAL_PG_ROLE_OVERLAP`；请为 `mega2` 与 `megaui` 使用相互独立的数据库。引擎迁库连接上限至少为 4（`-1` 无限制或 `>= 4`）。

当 `database.external_prebuilt=false` 且通过 `database.external_db_init_admin_url` 查询 `pg_database` 确认网站目标库尚未创建时，预检会跳过该未建库的逐库属主、`CONNECT`、库级 `CREATE`、ACL、schema `CREATE`/`USAGE` 与 `REVOKE CONNECT` 检查并将其记入 `absent_dbs`，同时继续校验所有已存在的受管库、全部已配置角色及无关库 B 的隔离性，并要求 `db_init_admin` 具备 `CREATEDB`（`EXTERNAL_PG_CREATEDB_REQUIRED`）、要求 `db_init_admin`、网站 `migrator` 与 `megaui` 登录的 `CONNECTION LIMIT` 为 `-1` 或 `>= 1`（`EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW`），且当 `db_init_admin` 与 `admin` 不同时可通过 `SET ROLE` 到达 `admin`（`EXTERNAL_PG_OWNER_TRANSFER_REQUIRED`）。容器启动后，在执行建库、授权或迁库之前，`website-db-init` 会先校验 `$managed_roles` 与 `$control_and_migrator_roles` 中的全部角色均存在于 `pg_roles`、满足 `rolsuper = false` 且 `rolcanlogin` 与预检确认的登录状态一致（已配置角色与 `LOGIN` 属主为 `true`，仅作属主的 `NOLOGIN` 角色为 `false`；否则报 `WEBSITE_DB_UNEXPECTED_STATE` 中止，出现漂移须重新执行预检）。随后，若 `rowCount === 0`（`CREATE DATABASE "<target>" WITH ALLOW_CONNECTIONS false`），`website-db-init` 先校验预检确实预期未建库（否则报 `WEBSITE_DB_MISSING_AFTER_PRECHECK` 中止），随后在 `db_init_admin != admin` 时**先**执行 `ALTER DATABASE "<target>" OWNER TO "<admin>"` 并执行 `SET ROLE "<admin>"`（避免 PostgreSQL `aclnewowner` 在移交属主时改写旧属主显式 ACL），再依次执行 `REVOKE CONNECT ON DATABASE "<target>" FROM PUBLIC`、`GRANT CONNECT ON DATABASE "<target>" TO <control_and_migrator_roles + megaui_role>`（严格授予预检确认的 `$control_and_migrator_roles` 与 `<megaui_role>`，不包含独立 `LOGIN` 的 `database.external_object_owner_role`）、`GRANT CREATE ON DATABASE "<target>" TO "<migrator>"`，写入 `COMMENT ON DATABASE "<target>" IS 'mega2:website-db-init:<project>:<target>'`，仅当上述库级 ACL 全部成功后才执行 `ALTER DATABASE "<target>" WITH ALLOW_CONNECTIONS true`（并在退出或异常时在 `finally` 中 `RESET ROLE`），随后先关闭该维护连接再建立 `<target>` 连接（保证 `CONNECTION LIMIT 1` 角色始终不超过 1 个并发会话），在 `<target>` 连接内执行 `GRANT USAGE, CREATE ON SCHEMA public TO <megaui_role + migrator [+ owner]>`（并在库属主与迁库身份不同时为其设置表/序列默认 DML 权限，退出或异常时 `RESET ROLE`），关闭该连接后再以 `<migrator>` 连接 `<target>` 在 `public` schema 上执行 `ALTER DEFAULT PRIVILEGES FOR ROLE <migrator>`（以及独立配置的 `<owner>`），为 `<megaui_role>` 自动授予新建表的 `SELECT, INSERT, UPDATE, DELETE` 与新建序列的 `USAGE, SELECT`，并在启动校验各阶段逐次关闭旧连接后再建立下一连接，确保 `drizzle-kit migrate` 启动时无残留并发连接。无论首次建库后、预检记为 `absent_dbs` 后的幂等重跑（`docker compose up` 重启发现 `rowCount === 1`），还是预检时已存在的网站目标库，`website-db-init` 在执行 `drizzle-kit migrate` 前都会统一核验目标库身份（已存在目标库校验 `pg_database.oid` 与预检记录的 `website_db_oid` 一致；引导/未建库模式校验 `shobj_description` 注释为 `mega2:website-db-init:<project>:<target>`）以及 `pg_catalog.pg_database` 与 `public` schema 状态（`datallowconn = true`、库属主、禁用 `PUBLIC` 连接、直接 `CONNECT` 与对应模式预期集合一致：引导模式严格为预检确认的控制/迁库角色与 `megaui` 登录，已存在目标库为预检确认的控制/迁库/`NOLOGIN` 属主集合及包含已核验 `LOGIN` 属主在内的允许 `$managed_roles` 子集、`megaui` 登录身份持有有效 `CONNECT` 权限、`migrator` 持有库级 `CREATE`、`<megaui_role + migrator [+ owner]>` 持有 `public` schema `USAGE, CREATE`，以及 `public` schema 下 `pg_default_acl` 已为 `megaui` 登录身份授出默认表（`SELECT, INSERT, UPDATE, DELETE`）与序列（`USAGE, SELECT`）DML 权限），同时复核网站目标库内全部非系统对象（relation）的属主（拒绝任何业务登录身份、超级用户、未核验角色或 `<migrator>` 未持有有效 `USAGE` 继承权限 `pg_has_role` 的属主；而经预检核验的 `NOLOGIN` 或 `LOGIN` 对象属主——其中独立 `LOGIN` 属主会归入 `$managed_roles` 接受 `REVOKE`/排空/`ADMIN OPTION`+`NOINHERIT`/B 隔离管控且不加入引导 `GRANT CONNECT`，但只要属主继承与默认授权成立仍允许作为已有对象属主——在引导模式下须属于 `<migrator>`、`<admin>` 与可选 `<external_object_owner_role>`，在已存在目标库模式下须属于 `<migrator>` 与预检已核验的 `<external_object_owner_role>`/推断属主）——发现任何权限或属主漂移、关闭连接的建库中断状态（`datallowconn = false`）、未完成的建库中断状态或业务登录/超级用户/未核验/不可继承对象属主均在 `drizzle-kit migrate` 之前失败关闭（`WEBSITE_DB_UNEXPECTED_STATE`）。若历史裸建库或初始化中断导致库处于关闭连接状态（`datallowconn = false`）、库属主错误、保留了 `PUBLIC` 连接权限、缺少迁库/对象属主建 schema 权限、缺少默认 DML 权限或存在业务登录/超级用户/未核验角色拥有的表或序列，针对处于关闭连接状态（`datallowconn = false`）的已存在网站目标库，重跑安装器会在角色预检前以 `EXTERNAL_PG_BUSINESS_UNREACHABLE` 失败关闭；其他已存在目标库重跑或重启 `docker compose up` 会按最小权限原则失败关闭（`EXTERNAL_PG_REVOKE_AUTHORITY_REQUIRED`、`EXTERNAL_PG_DIRECT_CONNECT_REQUIRED`、`EXTERNAL_PG_DB_CREATE_REQUIRED`、`EXTERNAL_PG_SCHEMA_PRIV_REQUIRED`、`EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED` 或 `WEBSITE_DB_UNEXPECTED_STATE`）；DBA 可按以下 SQL 恢复（并通过 `ALTER TABLE ... OWNER TO` / `REASSIGN OWNED BY ... TO` 转移业务登录、超级用户或未核验角色的既有对象属主；注意：直接重启已持久化 `expectAbsent=true` 的原 `docker compose up` 配置时，除 `<migrator>` 外还需补全 `<admin>` 及配置中的 `<external_object_owner_role>` 默认 DML 授权；若重新运行安装器预检，目标库会被重新归类为已存在，预检与容器要求 `<migrator>` 及任何 `<external_object_owner_role>`/推断属主的默认 DML 授权）：

```sql
ALTER DATABASE "<target>" OWNER TO "<admin>";
REVOKE CONNECT ON DATABASE "<target>" FROM PUBLIC;
GRANT CONNECT ON DATABASE "<target>" TO "<control_and_migrator_roles>", "<megaui_role>";
GRANT CREATE ON DATABASE "<target>" TO "<migrator>";
-- 直接重启原 expectAbsent=true Compose 配置时也须补写该库注释：
COMMENT ON DATABASE "<target>" IS 'mega2:website-db-init:<project>:<target>';
ALTER DATABASE "<target>" WITH ALLOW_CONNECTIONS true;
\c "<target>"
GRANT USAGE, CREATE ON SCHEMA public TO "<megaui_role>", "<migrator>" /* , "<external_object_owner_role>" if configured */;
ALTER DEFAULT PRIVILEGES FOR ROLE "<migrator>" IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "<megaui_role>";
ALTER DEFAULT PRIVILEGES FOR ROLE "<migrator>" IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "<megaui_role>";
-- 当 admin != migrator 且直接重启原 expectAbsent=true Compose 配置时必填：
ALTER DEFAULT PRIVILEGES FOR ROLE "<admin>" IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "<megaui_role>";
ALTER DEFAULT PRIVILEGES FOR ROLE "<admin>" IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "<megaui_role>";
-- 当配置了 database.external_object_owner_role 时，重新运行安装器预检与重启 Compose 均必填：
/* ALTER DEFAULT PRIVILEGES FOR ROLE "<external_object_owner_role>" IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "<megaui_role>"; */
/* ALTER DEFAULT PRIVILEGES FOR ROLE "<external_object_owner_role>" IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "<megaui_role>"; */
-- 若业务登录、超级用户或未核验角色在 "<target>" 中拥有既有表或序列：
/* ALTER TABLE "<schema>"."<table>" OWNER TO "<migrator>"; */
/* REASSIGN OWNED BY "<unexpected_owner>" TO "<migrator>"; */
```

在完整采样窗口内，安装器通过按 `(身份, 数据库)` 分组批量的只读 `BEGIN READ ONLY ... ROLLBACK` `psql` 会话核对角色、成员关系（分别采集并校验 `grantor_oid` 与随版本适配的直接选项 `direct_inherit`/`direct_set`，同时保留实际继承与 `SET` 权限 `inherit`、`set_option`）、依赖、逐库角色配置（将 `pg_db_role_setting` 中非零 `setrole` 通过 `pg_roles.oid` 还原为角色名，保持 `setrole = 0` 库级默认配置独立）、ACL、`pg_default_acl` 与会话在采样点的一致性（并在逐库重读 ACL 与默认 ACL 之后再次重读角色、成员与数据库列表），以排除与无关库 B（不含维护库 `postgres`）共用登录、通过受权组间接关联的成员登录或继承组的情况。说明：无关库 B 上保留 PostgreSQL 默认的 `PUBLIC CONNECT` 不会触发拒止（否则将阻断标准集群默认配置），且不启用继承（`inherit=false`）的 `admin -> managed` 授权边（包含 PostgreSQL 16+ `createrole_self_grant='set'` 生成的 `admin=false, inherit=false` 行）在 `admin` 拥有或访问库 B 时不会误判关联；隔离检查仅拦截直接或间接关联到 B 的受管角色、共享组或逐库角色配置。`external_pg_lock_state` 完整保存只读前像（含保存 `datacl` 的 `orig_managed_db_acl`、保存 `pg_db_role_setting` 的 `orig_managed_db_settings`、保存逐库 `datconnlimit` 的 `orig_connlimit`、`orig_schema_table_acl`、`orig_default_acl`、`orig_role_connlimits`、`orig_role_privs`、`orig_role_memberships`、`absent_dbs`、`lock_phase="unmodified"` 以及 `apply_order`）。唯一拟用的封连语句是针对已存在受管库的 `REVOKE CONNECT`，预检不执行它，也不修改维护库 `postgres`。

脱敏拒止代码说明：`EXTERNAL_PG_BUSINESS_UNREACHABLE`（业务库不可达，含重跑安装器时发现网站目标库处于 `datallowconn = false` 关闭状态）、`EXTERNAL_PG_ROLE_OVERLAP`（角色集合或成员关系重叠）、`EXTERNAL_PG_SUPERUSER_FORBIDDEN`（受管、控制或对象属主为超级用户）、`EXTERNAL_PG_LOGIN_REQUIRED`（非纯属主角色缺少 `LOGIN`）、`EXTERNAL_PG_CREATEROLE_REQUIRED`（`admin` 缺少 `CREATEROLE`）、`EXTERNAL_PG_ADMIN_OPTION_REQUIRED`（`admin` 对受管角色缺少 `ADMIN OPTION`）、`EXTERNAL_PG_ADMIN_INHERIT_FORBIDDEN`（`admin` 对受管角色启用了继承）、`EXTERNAL_PG_SIGNAL_BACKEND_REQUIRED`（`admin` 缺少可用的 `pg_signal_backend` 权限）、`EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW`（`mega2_migrator` 连接上限为 `0..3`）、`EXTERNAL_PG_CREATEDB_REQUIRED`（网站库尚未创建时 `db_init_admin` 缺少 `CREATEDB`）、`EXTERNAL_PG_OWNER_TRANSFER_REQUIRED`（`db_init_admin` 无法 `SET ROLE` 至 `admin`）、`EXTERNAL_PG_PUBLIC_SCHEMA_REQUIRED`（受管库缺少 `public` schema）、`EXTERNAL_PG_OWNER_UNREACHABLE`（迁库身份未直接持有或有效继承网站对象属主）、`EXTERNAL_PG_REVOKE_AUTHORITY_REQUIRED`（受管库不由 `admin` 拥有）、`EXTERNAL_PG_MIGRATOR_CONNECT_REQUIRED`（迁库角色对已存在受管库缺少直接 `CONNECT`）、`EXTERNAL_PG_DIRECT_CONNECT_REQUIRED`（控制/迁库缺少直接 `CONNECT`、存在 `PUBLIC` `CONNECT` 或多余第三方授权）、`EXTERNAL_PG_SCHEMA_CREATE_REQUIRED`（业务角色对 `public` 缺少 `CREATE`）、`EXTERNAL_PG_DB_CREATE_REQUIRED`（网站库已存在时迁库身份缺少库级 `CREATE`）、`EXTERNAL_PG_SCHEMA_PRIV_REQUIRED`（网站库已存在时 `megaui` 登录、迁库身份或可选 `database.external_object_owner_role` 对 `public` 缺少 `USAGE` 或 `CREATE`）、`EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED`（非预建网站库已存在时缺少 `public` schema 默认表/序列 DML 权限）、`EXTERNAL_PG_SHARED_ROLE`（与无关库 B 存在角色/组/配置关联）、`EXTERNAL_PG_CATALOG_CHANGED`（采样窗口内目录漂移）、`EXTERNAL_PG_CATALOG_UNREADABLE`（目录输出格式非法）、`BACKUP_CONSISTENCY_UNPROVABLE`（导出/还原预检无法证明可加锁、可读且一致的备份前像）、`EXTERNAL_PG_PREPARED_XACTS_PRESENT`（受管库中存在未决 2PC 预备事务）以及 `EXTERNAL_PG_ROLE_PRECHECK_FAILED`（角色或目标库在目录中缺失，例如无效的 `database.external_object_owner_role`）。

管理身份还须持有 `pg_signal_backend` 成员权（PostgreSQL 16+ 须具备可继承的 `USAGE`；PostgreSQL 15 及更早版本在使用 `NOINHERIT` 时检查 `MEMBER`，向后端发信号前需先执行 `SET ROLE pg_signal_backend`）。缺少可用的 `pg_signal_backend` 权限、迁库角色仅靠继承获得 `CONNECT`，或将受管角色授予受管集合与指定管理身份之外的任何角色（包括无关库 B 中使用的登录角色；网站迁库角色的属主继承仅限于对象属主，不得授予业务 DSN 登录角色），都会在写入前中止。在 PostgreSQL 16+ 上，若曾由其他 `CREATEROLE` 角色创建受管角色，请收回其遗留的创建者授权或通过指定管理身份重建该角色；请由数据库管理员分离登录并核对直接授权后重试。

### 导出和还原预检

即使是 `storage-only` 也要提供 `database.external_admin_url`。可选 `database.external_export_url` 指定只读导出身份。执行 `REVOKE CONNECT` 前，每个已存在的受管库（范围包括启用的 `views`）会在单个 `BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY` 事务内完成导出端 schema、表、锁与 RLS 检查并随即回滚（`ROLLBACK`；显式指定 `READ COMMITTED` 可覆盖诸如 `REPEATABLE READ` 等更严格的会话默认隔离级别，确保加锁后复读能观测到并发提交的 DDL）：核验所有非系统 schema 的 `USAGE`（其中必须包含 `public`）、每张表、分区表和物化视图的 `SELECT`、对所有受管表和分区表执行 `ACCESS SHARE`（`NOWAIT`）`LOCK TABLE`、对已填充物化视图执行 `SELECT ... LIMIT 0`（该语句本身获取 `AccessShareLock`，并受 `lock_timeout='2s'` 约束）、对未填充物化视图执行 `pg_catalog.pg_relation_size(c.oid)`（在不扫描数据行的前提下获取受 `lock_timeout='2s'` 约束的 `AccessShareLock`）、加锁后的 OID、填充状态（`c.relispopulated`）、权限与 RLS 一致性复核，并与管理身份目录前像核对 schema 及合格关系（`r`/`p`/`m`，排除非表与物化视图的其余关系类型）身份完全一致（同时保留存在 schema 但零合格表的合法场景）。PostgreSQL 拒绝对物化视图执行 `LOCK TABLE`，也拒绝对未填充物化视图执行 `SELECT ... LIMIT 0`，因此通过 `pg_relation_size` 探测未填充物化视图并在加锁前后快照中对比 `c.relispopulated`，可验证其可加锁性并拒绝并发填充漂移。RLS 表要求 `BYPASSRLS`，或由未强制 RLS 的精确表属主（`c.relowner = r.oid`，不依赖继承角色权限）导出。禁止使用 `--enable-row-security`（含 `--enable-row-sec` 等缩写形式），否则可能漏行（`precheck(..., dump_args=...)` 会校验传入的 `dump_args`，而 `pg_dump` 调用本身及运行时的 `--enable-row-security` 强制拦截接线仍归属 `DL-105`）。之后再执行独立的还原与序列探测。对于既有外部 PostgreSQL 部署，请配置专用的只读 `database.external_export_url` 角色并为其授予 `pg_read_all_data` 外加全部非系统序列的 `USAGE`（或所有非系统 schema 的 `USAGE` 及全部受管表、分区表和物化视图的 `SELECT`，外加全部非系统序列的 `USAGE` 与 `SELECT`），同时对启用了 RLS 的表授予 `BYPASSRLS`（或由未启用 `FORCE ROW LEVEL SECURITY` 的直接表属主导出）。

导出事务回滚后，独立只读查询逐库核验还原授权与序列访问权限：管理身份核验库级 `CREATE`（即 PostgreSQL 在重放 `ALTER SCHEMA ... OWNER TO` 时对当前执行角色的要求，因此 schema 属主自身无需库级 `CREATE`）、对象属主覆盖授权（PostgreSQL 16+ 须具备 `SET` 成员权，PostgreSQL 16 以下须具备 `MEMBER` 成员权，覆盖库属主以及含空 schema 在内的所有非系统 schema、非扩展成员关系 `pg_class`［排除跟随其父表属主的索引 `relkind IN ('i', 'I')`，含复合类型底层关系 `relkind = 'c'`，但当其 `pg_type` 行 `c.reltype` 带有 `deptype = 'e'` 时豁免］、例程 `pg_proc`［不得标记为 `LEAKPROOF`（`proleakproof = true`）或声明规划器 `SUPPORT` 函数（`prosupport::oid <> 0::oid`），且除聚合函数 `prokind = 'a'` 在用户自定义时亦记录为 `prolang = internal`、仅保留 `proleakproof`、`prosupport`、属主与 schema 校验外，其余非扩展例程的语言 `pg_language` 须为 `lanpltrusted = true` 的可信语言并对管理身份授予 `USAGE`］、独立非数组类型 `pg_type`［`typrelid = 0`］、外部服务器 `pg_foreign_server`［对每个非扩展成员服务器，管理身份与目标 `srvowner` 还须通过 `srvfdw` 对所引用的外部数据包装器具备有效 `USAGE`，包括默认 `fdwacl` 为 NULL 的扩展属主包装器如 `postgres_fdw`］、外部表 `pg_foreign_table`［对每个非扩展成员外部表 `relkind = 'f'`，管理身份须通过 `has_server_privilege` 对经由 `ftserver` 所引用的 `pg_foreign_server` 具备有效 `USAGE`，包括扩展属主服务器］、用户映射 `pg_user_mapping`［通过公开视图 `pg_user_mappings` 仅检查存在性与身份字段 `umid`、`srvid` 与 `umuser`，绝不读取 `umoptions`/凭据；对每个与 `pg_foreign_server` 关联的非扩展成员映射，`PUBLIC`（`umuser = 0`）与第三方映射均要求对 `srvowner` 具备有效继承 `USAGE`，而针对 `current_user` 的自身映射则要求通过 `has_server_privilege` 对该服务器具备有效 `USAGE` 或对 `srvowner` 具备有效 `USAGE`］、发布 `pg_publication`［非扩展成员发布的属主还须对当前数据库具备有效 `CREATE` 权限；对于普通 `FOR TABLE` 发布（`pg_publication_rel`），管理身份还必须同时持有发布属主（`pub.pubowner`）与每张已发布表属主（`c_pub.relowner`）的有效 `USAGE` 成员权；且拒绝 `FOR ALL TABLES` 及 PostgreSQL 15+ 限 schema 发布 `FOR TABLES IN SCHEMA`］以及非系统 schema 中的扩展统计 `pg_statistic_ext`、排序规则 `pg_collation`、编码转换 `pg_conversion`、操作符 `pg_operator` 与文本搜索配置/词典 `pg_ts_config`/`pg_ts_dict` 属主；此外，在非超级用户 `pg_restore` 重放模式下（`COPY ... FROM stdin`、`ADD CONSTRAINT`、`CREATE TRIGGER`、`ALTER ... ALTER COLUMN ... SET DEFAULT`、`COMMENT ON ...`、`SECURITY LABEL ON ...`、`REFRESH MATERIALIZED VIEW`、`setval`、`CREATE INDEX`、`CREATE STATISTICS` 与 `CREATE USER MAPPING` 均在 `ALTER ... OWNER TO` 之后以 `current_user` 身份执行），管理身份还**必须**对每个非扩展成员 `relkind IN ('r', 'p', 'm', 'S')` 关系自身属主、对带有非 `_RETURN` `pg_rewrite` 规则、带注释或安全标签的 `_RETURN` `pg_rewrite` 规则、非扩展成员且非内部 `pg_trigger` 触发器（例如 `INSTEAD OF` 触发器）、列默认值（`pg_attrdef`）或参与重写/对象依赖环（`pg_rewrite`/`pg_depend`，`pg_dump` 对此类视图可能生成占位空视图并延后执行 `CREATE OR REPLACE VIEW`）的非扩展成员视图（`relkind = 'v'`）属主、对作为分区（`relispartition = true`）或 `pg_inherits` 继承子表（同时要求通过 `inhparent` 对每个 `pg_inherits` 父表属主 `par.relowner` 持有有效 `USAGE`，含扩展属主父表），或带有非扩展成员且非内部 `pg_trigger` 触发器、列默认值（`pg_attrdef`）、未验证（`NOT VALID` / `convalidated = false`）、带注释或安全标签，或参与依赖环的 `pg_constraint` 约束（经 `pg_depend` 穿过例程/内部类型回指该外部表时，`pg_dump` 会将 `ALTER FOREIGN TABLE ... ADD CONSTRAINT` 延后至 `ALTER ... OWNER TO` 之后；而带普通内联已验证检查的无环外部表仍仅需 `SET`/`MEMBER`）的非扩展成员外部表（`relkind = 'f'`）属主、对带有未验证（`NOT VALID` / `convalidated = false`）`pg_constraint` 约束（经 `contypid` 关联）或通过域约束/默认值参与依赖环（经 `pg_depend` 穿过例程/内部类型回指该域时，`pg_dump` 会将 `ALTER DOMAIN` 延后至 `ALTER ... OWNER TO` 之后；而带普通内联已验证检查的无环域仍仅需 `SET`/`MEMBER`）的非扩展成员独立域（`pg_type` 的 `typrelid = 0`）属主、对任何带有注释（`pg_description`/`pg_shdescription`）或安全标签（`pg_seclabel`/`pg_shseclabel`）的非扩展成员数据库（`pg_database`）、非系统 schema（`pg_namespace`）、关系/列（`pg_class` 的 `relkind IN ('v', 'f', 'c')`，含 `objsubid > 0` 列）、复合类型（`relkind = 'c'` 经 `c.reltype` 关联的 `pg_type`）或受检目录对象（`typrelid = 0` 的 `pg_type` 含经 `contypid` 关联的域 `pg_constraint` 约束、`pg_proc`、`pg_statistic_ext`、`pg_collation`、`pg_conversion`、`pg_operator`、`pg_ts_config`、`pg_ts_dict`、`pg_foreign_server`、`pg_publication`）属主、对非扩展成员索引（`relkind IN ('i', 'I')` 且其父表非扩展成员）经 `pg_index.indrelid` 关联的父表属主（`parent.relowner`），对非扩展成员扩展统计（`pg_statistic_ext`）经 `pg_statistic_ext.stxrelid` 关联的父表属主（`parent.relowner`），以及对非扩展成员 `PUBLIC`（`umuser = 0`）或第三方 `pg_user_mapping` 条目对应的 `srvowner`（自身映射则允许通过 `has_server_privilege` 或 `srvowner` 的 `USAGE`）持有有效继承权（`pg_has_role(..., 'USAGE')`）；对于包含受检对象的已填充非系统 schema，管理身份自身须具备所在 schema 的 `USAGE` 与 `CREATE`，且各受检对象属主须具备所在 schema 的 `CREATE`，且对于包含受检非扩展成员关系（`pg_class`）、独立类型（`pg_type`）、例程（`pg_proc`）或其余受检 schema 对象（`pg_statistic_ext`、`pg_collation`、`pg_conversion`、`pg_operator`、`pg_ts_config`、`pg_ts_dict`）的非 `public` 自定义 schema（`n.nspname <> 'public'`），管理身份（`pg_has_role(current_user, n.nspowner, 'USAGE')`）与各受检对象属主（`pg_has_role(owner, n.nspowner, 'USAGE')`）还必须对 schema 属主（`n.nspowner`）持有有效 `USAGE` 成员权（因为 `pg_dump` 会在 schema ACL 之前输出 `CREATE SCHEMA` 与 `ALTER SCHEMA ... OWNER TO`，且全新空目标库不会预先创建自定义 schema）；而任何非扩展成员的基类型/壳类型 `pg_type.typtype IN ('b', 'p')`、非可信语言、标记为 `LEAKPROOF`（`pg_proc.proleakproof`）或声明规划器 `SUPPORT` 函数（`pg_proc.prosupport::oid <> 0::oid`）的例程、外部数据包装器 `pg_foreign_data_wrapper`、事件触发器 `pg_event_trigger`、非内置访问方法 `pg_am`［`oid >= 16384`］、非内置过程语言 `pg_language`［`oid >= 16384`］、`FOR ALL TABLES`（`puballtables`）或 PostgreSQL 15+ 限 schema（`pg_publication_namespace`）发布或非系统 schema 中的操作符类 `pg_opclass`/操作符族 `pg_opfamily`/文本搜索解析器与模板 `pg_ts_parser`/`pg_ts_template` 会直接拒绝，因为 PostgreSQL 要求超级用户权限才能在非超级用户控制角色下重建或变更它们，扩展成员行（`deptype = 'e'`，以及 `pg_proc` 中 `deptype = 'i'` 的范围类型内部构造函数）保持豁免）、ACL 还原授权（任何扩展成员对象上的非 NULL ACL——`pg_depend.deptype = 'e'`，包括通过 `typrelid` 关联到扩展所属 `pg_class` 的 `pg_type`，以及 `pg_proc` 中 `deptype = 'i'` 的范围类型内部构造函数——无论位于哪个 schema［包括安装在 `pg_catalog` 或 `information_schema` 中的扩展，而被 `pg_dump` 跳过的非扩展 `information_schema` / `pg_toast*` / `pg_temp*` 对象以及未修改的非扩展 `pg_catalog` 内置对象（其有效 ACL 与 `pg_init_privs` 中 `privtype = 'i'` 行一致——列级权限以 `pg_class` 与 `objsubid = attnum` 为键——或在 `pg_init_privs` 无记录时等于 `acldefault(...)`——对 `pg_attribute` 为 `'{}'::aclitem[]`）保持豁免］，即使在源库已将其属主改为 `admin` 或由 `admin` 继承的非超级用户角色，也会直接保守地以 `BACKUP_CONSISTENCY_UNPROVABLE` 拒绝，因为 `pg_dump` 不会为扩展成员生成 `ALTER ... OWNER TO`，且在全新目标库执行 `CREATE EXTENSION` 时会在目标库初始属主下重建它们；对于任何带有非 NULL ACL 的非扩展成员对象——`pg_database`、非系统 `pg_namespace`、`pg_class`、未删除的普通列 `pg_attribute.attacl`、非系统 `pg_proc`、独立/复合非数组 `pg_type`［`typrelid = 0` 或关联 `pg_class.relkind = 'c'`，排除普通关系行类型与伴生数组类型］、`pg_foreign_data_wrapper.fdwacl`、`pg_foreign_server.srvacl` 或 `pg_language.lanacl`——以及任何有效 ACL（`COALESCE(acl, default)`）偏离其 `pg_init_privs`（`privtype = 'i'`，列级权限以 `pg_class` + `objsubid = attnum` 为键）或 `acldefault(...)`（对 `pg_attribute` 为 `'{}'::aclitem[]`）初始权限的非扩展 `pg_catalog` 内置对象（`pg_namespace`、`pg_class`、`pg_attribute`、`pg_proc`、`pg_type`；非扩展 `information_schema`、`pg_toast*` 与 `pg_temp*` 对象因被 `pg_dump` 跳过而豁免），以及任何库级 `defaclnamespace = 0` 或非系统 schema 的 `pg_default_acl` 默认权限条目 `defaclrole`，管理身份均须具备对应对象属主或 `defaclrole` 的 `USAGE` 成员权，对任何限 schema 对象（`pg_class`、`pg_attribute`、`pg_proc`、`pg_type`）或限 schema 默认权限还须具备所在 schema 的 `USAGE`，且其中任意 `aclitem` 的授权者既非 `current_user` 又非该属主/`defaclrole` 时直接拒绝，因为 `pg_dump`/`pg_restore` 会通过仅超级用户可执行的 `SET SESSION AUTHORIZATION` 重放委托授权）以及不存在 PostgreSQL 大对象（不支持 `pg_largeobject_metadata`，若存在任何大对象将直接拒绝）；同时导出身份核验每个非系统序列的 `USAGE` 与 `SELECT`，并确认每条返回记录的 `(schema, name)` 序列身份唯一且与管理身份目录前像中的 `kind = 'S'` 序列清单完全一致。由于 `admin -> managed` 采用 `ADMIN OPTION` 且关闭继承（`INHERIT FALSE`，具备 `SET`/`MEMBER` 而无 `USAGE`；PostgreSQL 16+ 须保留默认 `SET` 成员选项，否则 `RESTORE` 对象属主检查无法通过），导出身份无法在受管角色拥有的序列上持有 `USAGE` 而不触发不可重放的非 NULL ACL（`relacl` 授权者校验）。因此，由业务登录角色（`external_mega2_url`、`external_views_url`、`external_megaui_url`）直接拥有的非扩展 `r`/`p`/`m`/`S` 关系（表、分区表、物化视图、序列），或任何因非 NULL ACL 或移交属主后的后续操作而要求继承属主 `USAGE` 的受检对象（例如带非 `_RETURN` 规则、触发器、默认值、注释、安全标签或参与重写/对象依赖环的视图），都会以 `BACKUP_CONSISTENCY_UNPROVABLE` 拒绝，因为 `admin` 对受管角色设有 `INHERIT FALSE`（相对地，在 `storage-only` 模式下，`relacl` 为 NULL 且不参与依赖环、无非 `_RETURN` 规则、触发器、列默认值及注释/安全标签的无环普通 `public` 视图仅需 `SET`/`MEMBER` 权限，而 `megaui`/`views` 模式下的网站角色重叠拒止已在更早的角色预检阶段执行）——请在 PostgreSQL 16+ 上将此类对象的属主转移给由 `admin` 继承的独立非受管属主/迁库角色，或在 PostgreSQL 15 上转移给 `admin`。在 PostgreSQL 16+ 上，逐条成员授权选项允许管理身份对 `$managed_roles` 保持 `ADMIN OPTION` 且 `INHERIT FALSE`，同时对独立的非受管属主角色（例如 `mega2_migrator` 或未配置登录的 `NOLOGIN` 属主角色）持有 `SET` + `USAGE` 成员权，由该角色拥有全部表、`SERIAL`/identity 序列、例程、类型以及任何带有非 NULL ACL 或 `pg_default_acl` 条目的对象，并对专用导出角色授予所有非系统序列的 `USAGE, SELECT` 权限；针对标准 Compose 外部数据库部署（其中没有 `mega2-migrator` 服务，`mega2` 通过业务 DSN 自动执行迁移），请配置可持续的 PostgreSQL 16+ `NOLOGIN` 属主拓扑 `CREATE ROLE mega2_owner NOLOGIN; GRANT mega2_owner TO <admin>, <app> WITH SET TRUE, INHERIT TRUE; ALTER ROLE <app> IN DATABASE <db> SET role = mega2_owner; GRANT CREATE ON SCHEMA public TO mega2_owner; ALTER DEFAULT PRIVILEGES FOR ROLE mega2_owner IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO <export_role>;`（若启用了独立 `views` 库亦同），使 `mega2` 自动迁移创建由 `mega2_owner` 拥有且具备可重放默认序列权限的对象，从而确保首次安装与后续安装器重跑均能通过预检而不会触发 `BACKUP_CONSISTENCY_UNPROVABLE` 或 `EXTERNAL_PG_ROLE_OVERLAP`。但在 PostgreSQL 15 上，`INHERIT` / `NOINHERIT` 属于角色级属性，统一作用于所有直接成员关系而非逐条授权的 `WITH INHERIT`，且 SQL 中的 `MEMBER` 回退无法满足 `r/p/m/S` 关系、带有可重放或带注释/安全标签 `pg_rewrite` 规则、非内部触发器、列默认值（`pg_attrdef`）或参与重写/对象依赖环（`pg_rewrite`/`pg_depend`）的视图、作为分区（`relispartition = true`）或 `pg_inherits` 继承子表（且其 `pg_inherits` 父表属主 `par.relowner` 也须持有有效 `USAGE`），或带有非扩展成员且非内部触发器、列默认值（`pg_attrdef`）、未验证（`NOT VALID` / `convalidated = false`）、带注释/安全标签或参与依赖环的 `pg_constraint` 约束的外部表（`relkind = 'f'`）、带有未验证（`NOT VALID` / `convalidated = false`）`pg_constraint` 约束或通过约束/默认值参与依赖环（`pg_depend`）的独立域（`pg_type` 的 `typrelid = 0`）、任何带有注释（`pg_description`/`pg_shdescription`）或安全标签（`pg_seclabel`/`pg_shseclabel`）的非扩展成员数据库/schema/关系/列/复合类型（经 `c.reltype` 关联的 `pg_type`）/受检目录对象（含域 `pg_constraint` 约束）、`pg_index.indrelid` 索引、`pg_statistic_ext.stxrelid` 扩展统计、非扩展成员 `PUBLIC`（`umuser = 0`）或第三方 `pg_user_mapping` 条目（要求 `srvowner` `USAGE`；自身映射要求 `has_server_privilege` 或 `srvowner` `USAGE`）以及任何带有非 NULL ACL 的对象（这些均要求 `USAGE`；不参与依赖环、不带此类规则、触发器、列默认值或 `NOT VALID` 约束且未带注释或安全标签的无环普通视图、无环未挂载且非继承的普通外部表、无环域［含带普通内联已验证检查的域］及其他非表对象在 PostgreSQL 16+ 上要求 `SET`、在 PostgreSQL <= 15 上要求 `MEMBER`）：`NOINHERIT` 管理身份无法对其他角色持有 `USAGE`，而 `INHERIT` 管理身份则会触发 `admin -> managed` 非继承校验拒绝。因此，PostgreSQL 15 上可落地的配置须由管理身份（`database.external_admin_url`）自身直接执行迁移——或在每次安装器重跑前将对象属主转移给 `admin`——使 `admin` 拥有全部 `r/p/m/S` 表、分区表、物化视图、`SERIAL`/identity 序列以及任何带有非 NULL ACL 或 `pg_default_acl` 条目的对象（实际即由 `admin` 直接拥有表、`SERIAL`/identity 序列、例程与类型），并向专用导出角色授予所有非系统序列的 `USAGE, SELECT` 权限（针对标准外部数据库部署建议升级至 PostgreSQL 16+）。扩展成员对象（`pg_depend.deptype = 'e'`，如 `pg_trgm` 函数以及通过 `c.reltype` 关联 `deptype = 'e'` 的扩展复合类型 `relkind = 'c'`，加上 `pg_proc` 中 `deptype = 'i'` 的范围类型内部构造函数）不纳入属主检查，因为 `pg_dump` 不为其生成 `ALTER ... OWNER TO`（注意：前文关于全部关系属主均须为非超级用户的规则仍适用于扩展成员关系）；但任何扩展成员对象（`pg_depend.deptype = 'e'`，加上 `pg_proc` 中 `deptype = 'i'` 的内部构造函数，且包括由 `scripts/traces_pg_trgm_bootstrap.sh --apply` 施加的 `EXECUTE` 授权）上的任何非 NULL ACL——无论位于哪个 schema（包括安装在 `pg_catalog` 或 `information_schema` 中的扩展，而被 `pg_dump` 跳过的非扩展 `information_schema` / `pg_toast*` / `pg_temp*` 对象以及与 `pg_init_privs`［列级权限以 `pg_class` + `objsubid = attnum` 为键］/`acldefault` 一致的未修改非扩展 `pg_catalog` 内置对象保持豁免，已修改的 `pg_catalog` 内置 ACL 则须具备可重放的属主 `USAGE` 与授权者权限），即使在源库已将其属主改为由 `admin` 继承的非超级用户角色——都会直接保守地以 `BACKUP_CONSISTENCY_UNPROVABLE` 拒绝，因为 `pg_dump` 不会为扩展成员生成 `ALTER ... OWNER TO`，且全新目标库执行 `CREATE EXTENSION` 时会在目标库初始属主下重建它们（保持 `acl IS NULL` 默认权限的扩展成员，例如仅授予 schema `USAGE` 且 `proacl IS NULL` 的未改写 `pg_trgm`，仍可正常通过）。在 PostgreSQL 14 及更早版本上，默认 `public` schema 由初始超级用户拥有，除非变更属主（或升级至 PostgreSQL 15+），否则无法通过非超级用户属主/ACL 还原预检。每条 `RESTORE` 查询都在同一条 PostgreSQL 语句快照中同时返回 `create_db`、`owners`、`acl`、`no_large_objects`、规范化 `pg_namespace`/`pg_class` ACL 清单 `acls` 与 `pg_default_acl` 清单 `default_acls`，并与已保存前像比对（任意漂移报 `EXTERNAL_PG_CATALOG_CHANGED`）；全部导出与初始序列批次完成后，导出身份会首先对所有已存在的受管库再次核验 `SEQUENCES` 的 `USAGE`、`SELECT` 与 `(schema, name)` 清单一致，待全部最终导出序列探测完成后，管理身份连接再逐库重跑该单语句 `RESTORE` + `acls` + `default_acls` 快照核验，并在导出与序列探测前后分别将 `pg_auth_members` 角色成员关系与初始角色校验确认的规范前像比对（任意漂移报 `EXTERNAL_PG_CATALOG_CHANGED`），随后再在 `pg_database` 复核受管数据库列表（包括确认记入 `absent_dbs` 的库仍不存在）。注意：需要超级用户权限的 `FOR ALL TABLES` / `FOR TABLES IN SCHEMA` 发布以及独立非扩展过程语言 `pg_language`（`oid >= 16384`）会在 `RESTORE.owners` 中直接拒绝，而不可信扩展（`pg_extension`，例如 `postgres_fdw`，除非预先安装，否则在全新目标库执行 `CREATE EXTENSION` 需要超级用户权限；Mega2 使用的 `pg_trgm` 为可信扩展）、用户自定义类型转换（`pg_cast`）、转换器（`pg_transform`）以及逻辑复制订阅（`pg_subscription`）仍超出非超级用户还原预检覆盖范围。此外，schema `CREATE` 校验读取的是源库状态；由于 `pg_dump` 会在 `ALTER ... OWNER TO` 之后才输出 schema ACL，当 `public` 中存在由其他非受管角色拥有的对象时，向全新空目标库还原前需预先在目标库上为已存在的 `public` schema 授予 `CREATE`（例如 `GRANT CREATE ON SCHEMA public TO <owner>`），而对于已填充的非 `public` 自定义 schema（全新空目标库在 `pg_dump` 建 schema 前并不存在该 schema），则要求 `current_user` 与各受检对象属主均对 `n.nspowner` 持有有效 `USAGE` 成员权（`pg_has_role(current_user, n.nspowner, 'USAGE')` 与 `pg_has_role(owner, n.nspowner, 'USAGE')`），不得仅依赖源库上的 schema `GRANT` ACL。由于预检在各数据库上运行独立的只读（`ROLLBACK`）探测且不执行 `REVOKE CONNECT`，跨库导出、序列与还原校验提供的是切换前的采样点一致性（sample-point consistency），而非跨库原子快照；运行期跨库静默与切换复验由 `DL-105`+ 的实际隔离栅栏强制执行。遇到 `BACKUP_CONSISTENCY_UNPROVABLE` 请排查缺权、大对象或快照漂移。此外在逐库检查前后，管理身份分别在 `postgres` 上查询 `pg_prepared_xacts WHERE database = ANY($managed_dbs)`（绑定完整受管库列表，包含记入 `absent_dbs` 的库）；若受管库存在未决事务，则返回 `EXTERNAL_PG_PREPARED_XACTS_PRESENT`，请先向事务协调者确认结果再重试。无关库 B 中的未决事务不影响预检通过。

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
- **bootstrap 脚本：**把 `MEGA2_TRACES_PG_ADMIN_URL` 指到目标库，把 `MEGA2_TRACES_PG_APP_ROLE` 设为应用角色，再运行 `scripts/traces_pg_trgm_bootstrap.sh --check` 或 `--apply`。`--apply` 授予该角色 schema 的 `USAGE` 和其中函数的 `EXECUTE`，不授予 `CREATE` 或所有权。若 `pg_trgm` 已装在其它 schema，脚本以 `wrong_namespace` 停止，不移动也不删除它。views 库 `mega2_hp25_views` 是独立数据库：把管理员 URL 指到该库后运行同一脚本。需注意，外置导出预检会保守地以 `BACKUP_CONSISTENCY_UNPROVABLE` 拒绝任何扩展成员对象（`pg_depend.deptype = 'e'`，加上 `pg_proc` 中 `deptype = 'i'` 的内部构造函数，包括 `--apply` 授予的 `EXECUTE` 权限）上的任何非 NULL ACL——即使在源库已将其属主改为 `admin` 或由 `admin` 继承的其他非超级用户角色——因为 `pg_dump` 不会为扩展成员生成 `ALTER ... OWNER TO`，且全新目标库执行 `CREATE EXTENSION` 时会在目标库初始属主下重建它们。PostgreSQL 在首次执行 `GRANT`/`REVOKE` 时就会将默认权限物化为非 NULL 的 `proacl` 数组，后续 `REVOKE` 仍会保留非 NULL 的 `proacl` 而不会还原为 `NULL`，因此无论仅收回应用角色权限还是在源库执行 `ALTER FUNCTION ... OWNER TO`，均无法恢复 `proacl IS NULL` 或证明目标库 ACL 重放权限。若已在外置库上以超级用户执行过 `--apply`（导致 `proacl` 被物化），需注意 `DROP EXTENSION pg_trgm` 默认采用 `RESTRICT` 语义并在存在任何依赖对象时拒绝执行；运维人员必须先盘点 `pg_depend` 中的全部依赖对象并为每一个依赖对象制定明确的恢复方案，再执行 `DROP EXTENSION pg_trgm CASCADE` 并在 `mega2_extensions` 中洁净重建 `pg_trgm`、不再执行逐函数 `GRANT EXECUTE`（仅授予 schema `USAGE` 并保持默认 `proacl IS NULL` 即可，且下述「受控恢复」仅重建应用自有的 trace fragment GIN 索引，无法恢复被 `CASCADE` 连带删除的其他无关对象）。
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
`deployment.dry_run`、`deployment.confirm_wipe` 与 `deployment.regenerate_secrets`
（仅通过 `--regenerate-secrets` 命令行标志接受）均为单次运行标志（`persist=false`），
绝不会从持久化状态重载。

每个标量都有 `value_states` 标签：`unset`、`explicit`、`explicit-empty` 或 `auto`。
仅 `persist=true` 键的 `explicit` 与 `explicit-empty` 值会写入保存状态；自动派生的 URL 与
路径绝不固化进保存 JSON，每次加载都会重新计算。`paths.*` 覆盖共享数据根目录、各服务
bind 目录与 `paths.secrets_dir`；后者必须与派生路径 `$DEPLOY_DIR/secrets/$PROJECT` 一致
（任何不匹配的覆写均会在包括 `--print-config`、`config show` 与 `--dry-run` 在内的命令中以
`UNSAFE_PATH` 退出码 `2` 拒绝；历史保存的覆写可通过 `--unset paths.secrets_dir` 清除）。
执行 `config show` / `--print-config` 时，`deployment.deploy_dir` 会基于 `HOME`/当前工作
目录展开 `~` 与相对路径（默认 `$HOME/.mega2`），`compose.base_url` 会随 `compose.ref` 自动
派生；大多数 `MEGA2_*` 空字符串变量按 `${VAR:-}` 回退默认值，而六项 `${VAR+x}` 变量
（`MEGA2_RUSTFS_DIR`、`MEGA2_POSTGRES_DIR`、`MEGA2_REDIS_DIR`、`MEGA2_MEGA2_DATA_DIR`、
`MEGA2_TEST_PASSWORD`、`MEGA2_TEST_SSH_PUBKEY`）会保留显式空值为 `explicit-empty`
（其中四个服务目录显式置空时即便设置了 `MEGA2_DATA_DIR` 也回退为托管 Docker 卷）。

检查输出为每个标量报告 `provenance` 标签。六层优先级为
`Schema 默认值 < saved 手填状态 < --config < MEGA2_* 环境变量 < CLI 标志/--set/--secret-* < TUI 编辑`；
胜出标签为 `default`、`saved`、`config`、`env`、`secret-file`、`secret-fd`、`cli`、`tui` 与
`generated`（首次启用 Traces 自动生成 `traces.server_id` 时赋予），三个 CLI/秘密输入同属一个优先级层。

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

`paths.secrets_dir` 必须与派生路径 `$DEPLOY_DIR/secrets/$PROJECT` 一致（任何不匹配的覆写均会在包括 `--print-config`、`config show` 与 `--dry-run` 在内的路径中以 `UNSAFE_PATH`、退出码 `2` 拒绝；可使用 `--unset paths.secrets_dir` 清除历史保存的覆写）。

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
清除该选定文件中的键，而不会改写 `~/.mega2`）。`config show` 与普通或 `--dry-run` 模式下的 `--print-config`
只读读取 `<deploy_dir>/deploy-state.json` 而不修改磁盘（仅当非 `--dry-run` 的 `--print-config`
同时传入 `--secret-file` / `--secret-fd` 时，才会额外以 `0700` 确保创建/设置 `$DEPLOY_DIR/secrets/$PROJECT/` 目录，
仍绝不写入 `deploy-state.json`、Compose 片段或 `*.env` 密钥文件）；而单独传入 `--unset KEY`（不带导出动作）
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
`CONFLICTING_ARGUMENT`（退出码 `2`）拒绝；将 `--regenerate-secrets` 与已持久化在 `deploy-state.json` 中的键的
`--unset` 混用同样会在任何探测或写入前以 `CONFLICTING_ARGUMENT`（退出码 `2`）拒绝（请先单独执行 `--unset`）。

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
只读预览渲染绝不连接 Docker daemon，仅当存在历史证据、未完整状态或省略显式项目参数触发默认项目自动探测的
`--non-interactive --dry-run`，或执行 `--regenerate-secrets --dry-run` 时例外：当项目在顶层
`./deploy-local.sh` 上通过 `--set deployment.project_name=<project>` 显式指定（`-p` 不是
`./deploy-local.sh` 的参数），或在独立 `secrets_mgr.py` 上通过 `-p <project>` 显式指定、
可由已保存 `deploy-state.json` 唯一确定，或磁盘上仅存在匹配所请求模式的统一
`mega2` 状态时，对已完整的本地代际（无论是带 `.generation.json` 还是完整无标记的 DL-07 `.env` 集合，含规范
`deploy-local.compose.yml` 与安装器所写 `test-account.json`）执行普通 `--non-interactive --dry-run`
会走离线快速路径且零次调用 Docker；而省略显式项目指定（`./deploy-local.sh` 的
`--set deployment.project_name=<project>` 或独立 `secrets_mgr.py` 的 `-p <project>`）且无已保存项目时（包括磁盘上存在如 `secrets/mega2-linux` 等旧 YAML 命名状态的情形），
会在进入 `generation_complete` 前先执行只读 `docker ps -aq` / `docker volume ls` 发现以防范旧版与统一项目歧义；若存在非规范
`deploy-local.compose.yml`、含服务凭据的 `gateway.json`、缺少规范 `deploy-local.compose.yml`
的 `test-account.json`、DL-33 历史凭据或未完整本地状态，则会回到历史凭据探测并经
Python 直接调用只读 `docker volume ls`、`docker ps -aq` / `docker ps -q`、容器
`docker inspect` 与 `docker exec` 核对。另外，`--regenerate-secrets
--dry-run` 会按阶段逐级校验：若发现保留宿主绑定，可在调用 `docker compose config`
之前率先以 `ROTATION_REQUIRED` 提前退出；否则通过 `docker compose config` 解析
Compose 模型，并通过 `docker ps -aq` 与 `docker volume ls` 检查已有项目容器或卷
（若存在则在分阶段检查期间提前拒绝），随后才按需进入适用只读在线轮换检查——外置
`--regenerate-secrets --dry-run` 则会在资格校验后直接退出，不执行
Compose、卷或容器检查——全过程绝不修改容器、卷、持久别名或 `secrets/`。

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

在 `main()` 调用 `apply_stack --probe-ports` 启动 `docker compose up`（以及关闭旧网关或修改数据卷）之前，`compose_gen.py probe-ports` 对照 `--base-json $TMP_DIR/final.json` 进行统一校准——当提供 Compose 配置时，仅针对 `services` 中存在且已实际发布端口的受管服务推导待探测 TCP 角色（在重叠校验、合法性校验、探测与避让分配前统一排除在 `services` 中缺席的服务角色以及空 `ports: []` 或纯 UDP 发布的 bridge 角色——在严格/`--auto-avoid` 模式下与空发布一致放行、而在 `--apply-avoidance` 下以 `INVALID_VALUE` 拒绝缺席或未发布的受管角色，同时保留无 Compose 配置时的纯 Schema 探测）；在展开端口区间后按精确归一化的 `(service, tcp, target, bind_ip, published)` 端点对账：显式角色保持精确匹配校验，未显式覆写的默认角色按同目标首条声明规则确定性校准端口（存在未解决的 `< 1024` 低位角色或未发布 bridge 角色时延后跨角色 Schema 校验至避让解决阶段，防止其他角色复用旧默认端口时误触发 `PORT_CONFLICT`），同时继续探测并保留所有候选或额外映射（含低位 `1..1023` 保留 TCP 端点及 `local` 下激活的 `ports.rustfs_console` 等规则）；对于 `network_mode: host` 服务（含 `mega2`、`megaui-next`、`megaui-collab` 及带标签的 `nginx` 网关绑定地址与角色端口），同步将非显式配置校准为渲染 Compose 的 `command`/环境变量/标签实际监听参数并保留多服务各自独立端点，而对应角色在当前模式/作用域下未激活的额外发布统一归为非受管保留端点（拒绝 `--apply-avoidance` 宣称成功），全部校准端口及重算后的 `auto` URL（包括在校准 `access.bind_ip` 改变有效主机地址时重算全部依赖主机的 `auto` URL 并保留所有 `explicit`/`explicit-empty` 覆写）一并写入 `--apply-avoidance` 返回状态（且当仅 `ports.gateway_ssh` 在互不重叠的 `access.bind_ip` 上跨 `12222` 避让迁移时，完整保留已探测的隐式 `ports.mega2_ssh` 原端口 `12222` 或 `12223`（并记录为显式值）而不发生意外漂移）且逐一核验每个激活角色的 `(role, bind_ip, port)` 均与已探测或重探测避让端点一致，若与显式状态冲突则以 `PORT_CONFLICT` 拒绝，若受管角色被校准至不可落盘的低位端口（`< 1024`）且未被避让替换至 `1024..65535`，或内部服务使用非回环绑定地址、或网关绑定地址分裂不可统一表示，则 `--apply-avoidance` 直接以 `INVALID_VALUE` 失败关闭而绝不返回陈旧默认端口、绑定地址或 URL——随后对所有生效激活的宿主 `(bind_ip, host_port)` 执行真实 IPv4 TCP `bind()` 可用性探测，同时忽略未激活的纯 Schema 默认角色（`storage-only`、`local`、未开启 SSH 或 macOS 未显式发布的内部端口）。对于非 root 调用方在低位特权 TCP 端口（`< min(1024, ip_unprivileged_port_start)`）仅当 `bind()` 返回 `EACCES` 时的保留映射（绝不涵盖 `EPERM`、`root` 调用方或 `>= 1024` 端口；Docker daemon / OrbStack 仍可正常发布特权端口），探测器必须执行真实成功的不依赖特权可用性与监听核验（Linux 须 `ss` 退出码 `0` 或 `/proc/net/tcp{,6}` 实际可读成功，而非仅凭工具文件存在；macOS/BSD 结合 `INADDR_ANY` 内核绑定探测及 `netstat -an -p tcp` 合并 `lsof`，从而检出非 root `lsof` 或受限 `netstat` 不可见的 root 守护进程如 `cupsd`）与项目重装豁免（自属容器判定 `exempt_self`、外部监听以 `PORT_IN_USE` 阻断并给出 `>= 1024` 建议、不依赖特权的核验确认无冲突监听方放行 `available`、若不依赖特权的检查失败或不可用／无法归属证明则一律以 `PORT_EXEMPTION_CHECK_FAILED` 失败关闭），而在遇到 `EPERM` 或在 `>= 1024` 非特权端口／以 `root` 身份遇到 `EACCES` 时一律以 `PORT_BIND_PERMISSION_DENIED` 失败关闭。交互式 `assign_ports` / `choose_port` 按归一化 `(bind_ip, port)` 跟踪已选端口（对不同具体绑定 IP 保留独立端口，对通配重叠执行冲突校验，并将原始 `ip:port` 预留传入 `dl83_suggest_port`）并优先调用按地址与项目校验的 `compose_gen.py check-port`（`dl83_check_port`）后再回退至裸端口 `OUR_PORTS` 兜底——即便 `lsof`/`ss` 返回为空或失败仍执行可用性核验并利用进程列表补充占用诊断，遇到 `BIND_ADDRESS_UNAVAILABLE`（退出码 `3`）或未预期非零探针错误一律失败关闭，仅对退出码 `4` 发出告警并推迟至启动前严格复核——而 `apply_stack --probe-ports` 始终在拆除旧网关或修改卷之前执行最终严格核验。探测器严格识别并放行仅剩内核 `TIME_WAIT` 的端口（Linux 启用 `SO_REUSEADDR`，macOS 在 `EADDRINUSE` 后通过 `SO_REUSEADDR` 重试、对端 `0.0.0.0`/`127.0.0.1` 检查与监听套接字核对消歧），全程绝不启用 `SO_REUSEPORT` 或 `listen()`，并在每次探测后立即关闭套接字（起栈前宿主提取、bridge 目标端口解析、覆写配置渲染改写与重装自占发现统一将容器 `entrypoint` 与 `command` 合并为有效参数并共享同一 `mega2` CLI 命令解析器——先剥离可识别的 `tini`、`dumb-init`、`docker-init`、`catatonit`、`env`（不含 `env -S` 及 `--split-string`，含 GNU 长选项前缀缩写如 `--split=`/`--s=`）等初始化/环境包装器前缀，同时对 `network_mode: host` 下使用 `/bin/sh -c`、`env -S` 等未识别包装器、未知子命令、缺少/`null` `command`（继承镜像默认命令且无完整解析 `entrypoint`）或被 `volumes`/`configs`/`secrets`/`tmpfs`/`volumes_from` 挂载覆盖或替换其解析后可执行文件、包装器二进制或继承的 `/usr/local/bin/mega2` 入口的 `mega2` 调用保持失败关闭——继续探测保留的激活 Schema 角色以保留已证明的 `PORT_IN_USE` 冲突，并在不执行包装器文本且不授予重装自占豁免的前提下禁止返回 `ok=True`，直接以带键 `INVALID_CONFIG`（`compose.mega2`）拒绝（同时 bridge 模式 `mega2` 与无 Compose 的纯 Schema 调用不受影响）——统一按 `service http`、`service ssh`、`service multi <services...>` 解析 Clap 默认监听 `127.0.0.1:8000` / `2222`（即便省略 `--host`/`-p`/`--port`/`--ssh-port`），并严格依据选中子命令/位置服务列表判定 HTTP/SSH 激活以避免仅启 HTTP 的 `service multi http` 因附带未使用 `--ssh-port` 而误阻断或误认豁免；当 `network_mode: host` 的 `mega2` 显式仅启用部分服务如独立 `service ssh` 或 `ssh.enabled=true` 时配 `service http` / `service multi http`，未选中 Schema 角色从重叠校验、严格探测与 `--auto-avoid` 建议中排除；`ports_override_model` 改写 `command` 时保留 `entrypoint` 边界，并在 `--apply-avoidance` 返回前以 `INVALID_VALUE` 拒绝不可落盘的缺席角色或无法在不改写 `entrypoint` 前提下完成重写的拆分命令；同样地，`network_mode: host` 的 `nginx` 统一从容器 `entrypoint`/`command` 解析其实际生效的根配置文件、相对 `include` 前缀目录（`dirname(root_conf)`）与最后生效的一条 `-g` 全局指令（剥离可识别初始化/环境包装器与 `/docker-entrypoint.sh`，支持 `nginx`/`nginx-debug` 的后覆盖生效 `-c`/`-p`/`-g` 及 `-e` 参数，当 `-c` 指定其他根配置时忽略未启用的默认 `/etc/nginx/nginx.conf`，并在起栈变更前对仅设 `entrypoint` 而无命令、不支持的二进制/包装器/选项或未挂载解析的 `-c` 目标以 `INVALID_CONFIG` `compose.nginx` 失败关闭），始终将受支持的挂载配置（跨已声明文件、`configs` 与目录容器挂载按 Docker 最长前缀挂载优先级解析上述生效根配置——显式根配置仅独家跟踪其自身的 `include` 有界安全解析图，按 Nginx `glob(3)` 逐段匹配通配符（含跨混合目录与文件挂载的目录段通配符，并严格保持最长前缀挂载优先），且不跨 `/` 也不匹配未显式点号开头的隐藏文件，命中符号链接、超过有界遍历深度的目录 `include` 通配、目录挂载遮蔽 `/etc/nginx/nginx.conf` 且无可读根配置，以及非 bind 或不可解源挂载（如具名卷、`tmpfs`、`secrets`、`volumes_from` 或未指定本地 `file` 路径的 `configs`）遮蔽生效配置或 `include` 路径，均以 `INVALID_CONFIG` `compose.nginx` 拒绝，仅在继承镜像默认根配置时纳入 `/etc/nginx/conf.d/*.conf`，同时仅在未被任何已声明容器挂载覆盖时忽略标准非监听内置文件如 `/etc/nginx/mime.types`；跨 `http`/`stream`/`mail`/`server` 上下文跟随 `include` 指令，并对未在自身或嵌套 `include` 中声明任何 `listen` 的 `http { server { ... } }` 块，按启动身份补充默认通配监听 `0.0.0.0:80`（root／未指定 Compose `user`，含前导零 UID `0` 如 `00`）或 `0.0.0.0:8000`（正 ASCII 数字 UID），若具名启动用户导致默认端口不确定则以 `INVALID_CONFIG` `compose.nginx` 拒绝，且绝不应用于 `stream` 块或含任意显式 `listen` 的 `server` 块；同协议与同地址族内的通配监听与具体 IPv4 监听在未指定 `bind`、`backlog=` 等独立绑定参数时统一折叠为单条 `0.0.0.0:<port>` 套接字，同时保持 `[::]:port ipv6only=off` 与具体 IPv4 监听独立判定）与 `ai.gitmega.*` 标签及激活 Schema 网关角色按归一化 `(bind_ip, port)` 统一对账，使一致端点仅计数一次，额外保留 `listen` 端口均以独立 `compose.nginx.port.<port>` 键名探测，跨协议、`bind` 独立绑定或跨服务绑定地址冲突则以 `PORT_CONFLICT` 失败关闭——在 `server` 或顶层上下文中跨换行、引号、转义与 `#` 注释完整解析 Nginx 指令，忽略非 TCP（`udp`、`quic`、`unix:`）与纯 IPv6 监听（同时计入双栈 `[::]:port ipv6only=off` 及映射至对应精确 IPv4 的 `[::ffff:ipv4]:port ipv6only=off`），仅接受点分十进制 IPv4（`ip:port` 或缺省 `80` 的裸 `ip`）、`*:port`、纯端口与 `< 64` 个端口区间，在起栈变更前对主机名、`$` 变量、裸 `*`、缩写或非标准 IPv4、未带 `ipv6only=off` 的 IPv4 映射 IPv6 地址、`>= 64` 端口区间、不可解析的含监听上下文 `include` 指令、命中符号链接或格式错误的 TCP `listen` 指令以 `INVALID_CONFIG`（`compose.nginx`）拒绝——同样以 `INVALID_CONFIG`（`compose.nginx`）拒绝即使带有 `ai.gitmega.*-port` 标签但在继承默认根配置或通过现行 `include` 通配模式仍使镜像内未挂载 `/etc/nginx/conf.d/default.conf` 保持可生效的 `host` 网络 `nginx`（需显式挂载/覆盖 `default.conf`、`/etc/nginx/conf.d`，或在根配置/`include` 中排除该文件），以及默认 `/docker-entrypoint.sh`（同步解析 `env -i`/`-`/`--ignore-environment`、`-u`/`--unset`、`-C`/`--chdir` 与 `NAME=VALUE` 包装赋值）挂载了 `${NGINX_ENVSUBST_TEMPLATE_DIR:-/etc/nginx/templates}` 且 `${NGINX_ENVSUBST_OUTPUT_DIR:-/etc/nginx/conf.d}` 未受只读目录挂载保护的配置，以及在默认或 `/docker-entrypoint.sh` 入口下挂载 `/docker-entrypoint.d`（直接目录、子路径、`tmpfs`/非 bind 卷或祖先目录包含）或覆写 `/docker-entrypoint.sh` 脚本本身的配置（而直接使用 `nginx`/`nginx-debug` 入口不执行启动钩子，予以放行），并在 `compose.mega2`/`compose.nginx` 错误诊断中省略原始命令或入口参数文本——且当实际生效的挂载配置已完整解析（且不适用未挂载 envsubst 模板）时，将未被标签或已解析 `listen` 认领的非显式 `ports.gateway_*` 默认角色排除出主动探测并对 `--apply-avoidance` 以 `INVALID_VALUE` 拒绝，同时继续探测显式指定的网关角色，并与重装发现共享同一有界挂载/`include` 解析集合且在发现阶段失败关闭而不伪造豁免）：

- **外部占用阻断与自动避让**：若激活映射 `(bind_ip, port)` 被存活进程占用且不在豁免集合中，严格模式与 `--auto-avoid`（未应用避让）均以退出码 `2` 及结构化 JSON `PORT_IN_USE` 阻断起栈并列出全部冲突键名（`--auto-avoid` 附带 `suggestions`）；仅 `--auto-avoid --apply-avoidance` 在成功将建议写入状态后返回 `0`。`compose_gen.py suggest-port`（以及向导交互冲突提示调用 `dl83_suggest_port`）会在同一 `bind_ip` 上检索空闲可用端口并避开已保留的激活绑定（含 `0.0.0.0` 通配重叠）。不可绑定地址一律以 `BIND_ADDRESS_UNAVAILABLE` 失败关闭。副本数为 0（`scale: 0` / `deploy.replicas: 0`）的服务不参与端口探测与模式/网络推断；副本数大于 1 且共享固定宿主端口（bridge 或 `network_mode: host`）的服务直接以 `PORT_CONFLICT` 失败关闭。`network_mode: host` 下的 `megaui-next`／`website-next` 与 `megaui-collab` 仅在默认镜像或受支持的服务专属标准启动路径（`megaui-next`/`website-next` 为 `node`/`nodejs` 执行 `server.js` 或 `apps/web/server.js` 以及 `next start`（忽略 `HOSTNAME`、始终按通配 `0.0.0.0` 探测与发现，且在未显式设置非空 `PORT` 时以 `INVALID_CONFIG` 失败关闭）；`megaui-collab` 为 `megaui-collab`/`collab` 或 `docker-entrypoint.sh pnpm --filter @megaui/collab-server start`）及标准工作目录（`/app`、`/app/apps/web`、`/app/apps/collab-server`）下，且入口脚本、依赖包目录与运行时解释器均未被 Compose `configs`、`volumes`、`volumes_from`、`secrets`、`tmpfs` 或容器挂载（含相对路径结合 `working_dir` / `Config.WorkingDir` / `env -C` 解析）替换遮蔽时，才同步解析 `env` 包装器改写（`-i`/`-`/`--ignore-environment`、`-u`/`--unset`、`-C`/`--chdir`、`NAME=VALUE`；若 Compose `environment` 或 `env` 清除／置空端口变量且未重新赋值，或 `megaui-collab` 在缺少 `MEGA_COLLAB_PORT` 时受 `env` 传入 `PORT` 交叉影响，同样拒绝放行）并作用于有效环境变量端口，且当省略监听环境变量时统一按镜像默认监听端点（web 为 `0.0.0.0:7001`、collab 按镜像 `ENV` 为 `0.0.0.0:7002`，当 `MEGA_COLLAB_BIND` 显式置空或经 `env -i`/`-u` 清除时回退至 `127.0.0.1`）参与起栈前探测与重装发现（宿主占用时以 `PORT_IN_USE` 拒绝，与显式 `--set` 端口矛盾时以 `PORT_CONFLICT` 拒绝）；对已识别的非监听作业（`node -v`/`--version`/`-h`/`--help`、`megaui-collab`/`collab` 版本或帮助参数、`true`/`false` 以及 `prisma`/`drizzle-kit` 的 `migrate`/`generate`/`db push` 等安全维护子命令，拒绝 `studio`/`dev`），直接撤除其宿主监听探测与默认端口角色；对自定义脚本路径、非标准工作目录、被替换入口脚本、歧义或 `env -S`／清端口／空端口／不支持的 `NODE_OPTIONS` 监听、预加载或环境文件参数（如 `--inspect*`、`--debug*`、`-r`/`--require`、`--import`、`--loader`、`--experimental-loader`、`--env-file*` 或畸形引号）覆写一律在不泄露原始命令文本的前提下以 `INVALID_CONFIG`（`compose.<service>`）失败关闭且不授予重装自占豁免；若 `--apply-avoidance` 时因 `env` 包装器覆写监听环境变量而无法匹配避让端口，则以 `INVALID_VALUE` 拒绝。交互式端口选择与覆盖层生成同样会将由 `env` 命令包装器固定（`PORT` / `MEGA_COLLAB_PORT`）的 host 网络 `web`/`collab` 端口视为不可改写（修改或不可用时直接失败关闭），而仅覆写绑定地址（`HOSTNAME` / `MEGA_COLLAB_BIND`）的包装器仍允许避让换端口。交互式选口（`assign_ports`）与 `validate-ports` 同样会排除非 `mega2` 的零副本及未发布 TCP 端口的 bridge 角色（包括省略 `ports`、`ports: []` 或仅声明 UDP 的条目），从而既不抢占宿主机端口也不触发虚假 `PORT_CONFLICT`；对于未发布端口的 bridge `mega2` 或仅含 SSH 的 host 网络 `mega2`（`service ssh`／`service multi ssh` 或不可改写的仅 SSH 入口），关闭 SSH 时（或入口不可改写时）在起栈前携带 `ports.mega2_http` 失败关闭，开启 SSH 且入口可改写时则保留并发布预设或默认 HTTP 端口（与 `build-override` 改写为 `service multi http ssh` 一致），且 `apply_stack` 会跳过 `megaui` 下未激活可选 `web`/`collab` 角色（`ports: []`、纯 UDP 或零副本）的起栈后健康检查与访问地址输出（绝不生成空端口 URL），仅在 `access.scope=external` 或测试账号开通必需时于任何变更前携带 `ports.web` / `ports.collab` 失败关闭，并在固定包装器端口冲突或绑定地址无效／不可用时携带规范配置键（`ports.*`）直接失败关闭。对于现役（`scale: 0` / `replicas: 0` 时排除）`network_mode: host` 下的 `website-db-init`，仅当未被挂载替换遮蔽且使用其内置标准建库迁移脚本、省略默认命令或受支持工作目录下的已识别非监听维护命令时放行，对自定义覆盖命令及任何未识别的现役 `host` 网络服务（以及任何接入未解析 `network_mode: container:...` 或 `service:...` 命名空间的现役服务，无论是否存在其他本地 `host` 网络服务）均在起栈与变更前以 `INVALID_CONFIG`（`compose.<service>`）失败关闭且不泄露原始命令文本；同时，通过 `network_mode: service:<host_service>` 接入现役 `host` 网络命名空间的已识别受管服务均予放行并按宿主机监听服务统一探测与渲染。
- **既有现役项目重装豁免**：同项目原地重装或升级（`RECREATE=1`、`--exempt-project <project>`）时，`discover_project_active_ports()` 通过 `docker ps`/`inspect` 识别并仅豁免属于该项目 `com.docker.compose.project` 的非重启中、非失效且处于运行态的容器端口（严格排除已停止或 `Restarting=true`/`Dead=true` 容器、`com.docker.compose.oneoff=true`、不同 `com.mega2.authority_root`、纯 UDP 端口及其他项目容器），同时覆盖 Docker bridge 运行时 `NetworkSettings.Ports`（仅采信具名非空字符串型合法 IPv4 `HostIp` 的运行时发布记录，绝不把缺失、`null`、空串或非字符串 `HostIp` 隐式视作 `0.0.0.0`，亦绝不采信 IPv6 `::` 条目或纯 `HostConfig.PortBindings`）与 Linux `network_mode: host` 监听（`mega2` 与起栈前提取一致地合并 `Entrypoint` 与 `Cmd`/`command`，先剥离 `tini`、`dumb-init`、`docker-init`、`catatonit`、`env`（不含 `env -S` 及 `--split-string`，含 GNU 长选项前缀缩写）等已识别初始化/环境包装器后再经共享 `service http`/`ssh`/`multi` 解析器处理，使带初始化包装器的自定义 `images.mega2` 容器继续保留 AC6 重装自占豁免，同时准确还原 `127.0.0.1:8000`/`2222` 默认端口、拒绝为 `service multi http` 上未启用的 `--ssh-port` 误授豁免，并在无法识别 shell/脚本包装器时失败关闭而不授予自占豁免，`megaui-next`、`megaui-collab` 及按相同 `entrypoint`/`command` 根配置、末条 `-g` 参数、隐式 `http` `server` 默认监听与同协议通配折叠规则有界且安全读取挂载与 `include` 引入的 `nginx` 配置（当包装器/选项或启动身份不确定、`-c` 目标未挂载、深度越界或非 bind 挂载遮蔽时均失败关闭而不伪造豁免））。`network_mode: host` 豁免要求 `State.Pid > 0` 并跨合并后的 `lsof`、`ss -H -ltnpe` 与 `/proc/net/tcp{,6}` 记录提供正向归属证明（避免 `lsof` 仅在其它地址部分可见时掩盖目标监听）：当监听 PID 可见时，任一重叠 `LISTEN` 套接字必须归属于 `State.Pid` 进程树（发现外部 PID 或混合场景即以 `PORT_IN_USE` 失败关闭）；当非 root `docker` 用户组安装器无法读取套接字 PID 时，必须同时满足 `ss -H -ltnpe` / `/proc/net/tcp{,6}` 的 UID 属于容器 PID 子树 UID 且通过 `docker exec` 在容器 PID 命名空间内确认该套接字 inode 归属（先尝试容器默认用户以支持 `megaui-next` `uid 1001` 等单非 root 容器，遇多 UID `/proc/*/fd` 无权读取时再重试 `--privileged -u 0`，并严格区分“已证伪不存在”与“不可读/不可验证”，前者以 `PORT_IN_USE` 拦截，后者以带键 `PORT_EXEMPTION_CHECK_FAILED` 失败关闭）。`0.0.0.0 -> 127.0.0.1` 收窄可豁免，但 `127.0.0.1 -> 0.0.0.0` 扩宽或切换至外部占用端口仍被阻断；Docker 检查异常一律以 `PORT_EXEMPTION_CHECK_FAILED` 失败关闭。
- **依赖 `auto` URL 选择性重算与显式保留**：调整端口映射时（`options_schema.recompute_port_dependent_urls` / `apply_port_updates` / `compose_gen.py recompute-urls`），仅重算依赖被修改端口且状态为 `auto` / `unset` 的派生 URL（如 `mega2.public_url`、`megaui.app_url`、`megaui.auth_url`、`megaui.trusted_origins`、`megaui.collab_url`、`megaui.collab_public_url`、`mega2.object_storage_url`、`gateway.*_url`，macOS `local` 仍固定 `.orb.local:9000`），完整保留所有 `explicit` / `explicit-empty` 手填值与无关配置不变，非法或低优先级变更原子拒绝、不污染原状态。同样地，`app.py build-override` 仅按字段严格格式重写精确匹配的自动回环 URL（`http://`/`ws://` 源站、`BETTER_AUTH_TRUSTED_ORIGINS` 与 `MEGA_OAUTH__ALLOWED_CORS_ORIGINS` 中的逗号分隔源站项、单段路径 `S3_PUBLIC_URL` 及回环 `postgres`/`postgresql`/`redis` 连接串，其中回环数据库/Redis 连接串在更新端口的同时保留原路径与查询参数），其余自定义主机名、锚点片段、不匹配协议以及源站自定义路径或查询参数一律原样保留。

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
| `cedar.enforcement` | enum | `off`（外部访问 `megaui` 下为 `enforce`） | `off`、`shadow` 或 `enforce`；非 `off` 时必须使用 `megaui` 模式且 `monorepo.push_policy=review`。当 `megaui` + `access.scope=external`（本机 PostgreSQL）时，默认并强制要求 `enforce`（显式设置为 `off` 或 `shadow` 会以 `CEDAR_POLICY_CONFLICT` 拒收）。 |
| `cedar.policy_path` | path | 未设置 | 可选宿主 Cedar 策略文件；当 enforcement 非 `off`（或 `--non-interactive`）且显式设置时，必须为存在且可读的普通文件。安装器只在本机核验该文件，不会挂载它。`mega2` 读取 `/.mega_cedar.json`，不会加载 `/run/mega2/cedar-policy.cedar`。 |
| `monorepo.push_policy` | enum | 按模式推导（`review` / `trunk`） | `trunk` 或 `review`；`megaui` 模式默认为 `review`，`storage-only` 模式固定为 `trunk`（由于 `/etc/mega2/config.toml` 将 `git.push_auth` 设为 `"none"`，`storage-only` 下设置 `review` 会被直接拒绝）。 |

会改写配置的 `./deploy-local.sh --set traces.enabled=true`（或 `--set=traces.enabled=true`）
会生成 version 4 非全零 UUID，记为 explicit（`provenance` 为 `generated`），
并在校验通过后于解析出的目标 `deployment.deploy_dir` 下通过共享的
`deploy-state.json.lock`（`locked_saved_state`）锁保护一次性持久化，后续命令复用同一
`traces.server_id` 且不会污染其他部署目录。提交同时会在 `deploy-state.json` 同级维护一个
`0600` 权限的代数计数文件 `.dl08-traces-gen` 用于协同回滚校验（未提交 Traces 状态时不创建该文件）。并发首次开启时采用先写入者的标识，
并发仅更新 `traces.scope` 时仅将本轮显式修改合入加锁快照并从加锁快照解析未修改的
`traces.server_id`，避免旧快照覆盖更新后的服务标识。
`derive_values`、`state-from-env`（向导确认前的种子读取）、`--print-config`、
`config show` 与 `--dry-run` 保持纯函数与只读，不创建 `deploy-state.json.lock`
也不写 `deploy-state.json`（因此预览输出的 `generated` `traces.server_id`
仅在本次读取有效，直到执行会改写配置的持久化保存后才会固定）。在命令行单独传入时，仅 `traces.enabled`、`traces.server_id`
与 `traces.scope` 会在会改写配置的 CLI 调用后自动持久化；`--set cedar.*` 与
`--set monorepo.push_policy=...` 遵循标准的非持久化 CLI `--set` 语义
（仅用于校验或配合 `--print-config` / `--dry-run` 渲染，不会自动写入 `deploy-state.json`）。
在交互向导（`apply_stack`）中，`commit-traces-identity` 会在用户确认后、最终发布
`dlwb-override.yml` 之前在 `deploy-state.json.lock` 锁内解析并提交 Traces 标识
（当 Traces 未启用且无 Traces 键需要持久化时跳过创建 `deploy-state.json` 与
`.dl08-traces-gen`；即便处于禁用且空状态，随后的 `dl08-state-check` 与发布校验
仍会创建 `0600` 权限的 `deploy-state.json.lock` 文件以串行化并发首次创建，期间
`deploy-state.json` 保持不存在，并在确认不存在后于释放锁时清理该 `.lock` 文件）；
若并发写入者已先行提交不同 UUID，则同步重渲染覆写文件，并保持 `dl07` 回滚保护武装直至
`deploy-state.json` 与 `dlwb-override.yml` 一致落地。

非法的 `traces.server_id` 会在写入任何状态之前以 `INVALID_TRACES_SERVER_ID` 拒收；
显式传入空值或 null 的 `traces.server_id`（例如 `--set 'traces.server_id='` 或 JSON `null`）
无论 `traces.enabled` 为何值都会在写盘前以 `TRACES_SERVER_ID_REQUIRED` 拒收
（省略传入时仍会在开启时自动生成；使用 `--unset traces.server_id` 在 Traces 关闭时会移除已保存标识，在 Traces 开启时会轮换为新生成的 UUID）。
纯空白的 `traces.scope` 会在写盘前以 `INVALID_VALUE` 拒收，且 `traces.scope` 中的
`$` 会在 Compose YAML 输出边界转义为 `$$`。`traces.enabled` 开启时，`compose_gen.py`
仅向 `mega2` 服务注入 `MEGA_TRACES__ENABLED`、`MEGA_TRACES__SERVER_ID` 与可选的
`MEGA_TRACES__SCOPE`（同时覆盖完整模型与 `images_only` 覆写路径）；
`cedar.enforcement` 为 `shadow` 或 `enforce` 时注入 `MEGA_CEDAR__ENFORCEMENT` 与
`MEGA_MONOREPO__PUSH_POLICY=review`（要求 `monorepo.push_policy=review` 且 `deployment.mode=megaui`，
否则在写任何文件前以 `CEDAR_POLICY_CONFLICT` 拒收）。由于 `storage-only` 模板沿用
`/etc/mega2/config.toml`（其默认设置 `[git] push_auth = "none"`），在 `storage-only`
下设置 `monorepo.push_policy=review` 或启用 Cedar（`shadow` / `enforce`）会在 Schema 层以
`CEDAR_POLICY_CONFLICT` 拒收，与 `validate.rs`（`git.push_auth="none" requires monorepo.push_policy="trunk"`）
保持一致；反之，将 `megaui` 切换为 `monorepo.push_policy=trunk` 时需配对显式的
`git.push_auth`（由 `DL-44` 提供）。当 `deployment.mode=megaui` 且 `access.scope=external`（本机 PostgreSQL）时，
`cedar.enforcement` 默认设为 `enforce`（不会将网关的 `enforce` 降级为 `shadow` 或 `off`），
任何显式传入的非 `enforce` 值都会在推导阶段以 `CEDAR_POLICY_CONFLICT` 拒收；
`compose_gen.py` 在完整模型与 `images_only` 覆写路径下对外部访问 `megaui` 均只输出 `enforce`，
`dl08_cedar_install_guard` 在发布前也会核验合并后的 `MEGA_CEDAR__ENFORCEMENT=enforce`
（同时保持 `access.scope=local` 的 `shadow` 支持不变）。当 `database.mode=external` 时，若显式启用任何
DL-08 开关（`traces.enabled=true`、`cedar.enforcement` 不为 `off`
或显式设置 `monorepo.push_policy=trunk`），安装器会在发生任何状态改写或生成 UUID 之前以
`UNSUPPORTED_EXTERNAL_OVERRIDE` 拒收（默认关闭的外置 PostgreSQL 安装仍可正常通过）。由于 `mega2` 直接读取仓库内的 `/.mega_cedar.json`
且不接受 `MEGA_CEDAR__POLICY_PATH`，`compose_gen.py` 绝不注入 `MEGA_CEDAR__POLICY_PATH`。
当运维在 `cedar.enforcement` 不为 `off` 或启用 `--non-interactive` 时显式提供非空 `cedar.policy_path`，若其不是已存在且可读的普通文件（在 `--non-interactive` 下随后的 `--set deployment.non_interactive=false` 也不能跳过该检查），`options_schema.py` 会以 `CEDAR_POLICY_FILE_MISSING` 失败中止。对 `cedar.policy_path` 使用符号链接（包括符号链接父目录）会被以 `UNSAFE_PATH`（键 `cedar.policy_path`）拒绝。`compose_gen.py` 不会挂载该宿主文件，
`mega2` 也不会加载 `/run/mega2/cedar-policy.cedar`。所有开关关闭时不向任何容器环境注入变量，但有两个有意为之的仅作用于 `mega2` 的例外：本机 PostgreSQL 的外部访问 `megaui` 模式会固定向 `mega2` 注入 `MEGA_CEDAR__ENFORCEMENT="enforce"` 与 `MEGA_MONOREPO__PUSH_POLICY="review"`，以与基础网关契约保持一致；此外，显式设置的 `monorepo.push_policy` 即使在 Traces 与 Cedar 均关闭时也会向 `mega2` 注入 `MEGA_MONOREPO__PUSH_POLICY`。
安装门控 `dl08_cedar_install_guard` 会在发布前合并校验基础 Compose 与覆写配置
（同时支持 YAML 块映射、行内映射 `{...}`、列表语法以及渲染后的 `final.json`），在校验前先解析 Compose 变量替换（`${VAR:-default}`、`${VAR-default}`、`${VAR:+alt}`、`${VAR:?err}`、`$VAR`，并保留 `$$` 字面转义），再逐一核验所有服务的 `MEGA_CEDAR__ENFORCEMENT`（拒绝空字符串 `""` 等非法值）是否为 `off`、`shadow` 或
`enforce`，在 `MODE=megaui` 且 `ACCESS=external` 时要求合并后的 `MEGA_CEDAR__ENFORCEMENT=enforce`，拒绝 `MEGA_MONOREPO__PUSH_POLICY=review` 与 `MEGA_GIT__PUSH_AUTH=none`、`MEGA_GIT__PUSH_AUTH=token` 或 `storage-only` 基础栈中任一项的组合（`GIT_PUSH_AUTH_CONFLICT`），在合并覆写后的校验阶段拒绝有效 `MEGA_GIT__PUSH_AUTH`（`token` 或 `none`，含 `storage-only` 隐式 `none`）与 `MEGA_GIT__SSH_RECEIVE_PACK=true` 的组合（`GIT_PUSH_AUTH_CONFLICT`），拒绝有效 `MEGA_GIT__PUSH_AUTH=none`（含 `storage-only` 隐式 `none`）与 `MEGA_GIT__ANONYMOUS_ACCESS=false` 的组合并报 `GIT_PUSH_AUTH_CONFLICT`（若私密 Compose 设置了 `MEGA_GIT__ANONYMOUS_ACCESS: "false"`，需显式 `--set git.anonymous_access=true` 覆写），拒绝 trunk 模式（或 `MEGA_MONOREPO__PUSH_POLICY` 为空的 `storage-only`）下未预置 `[[git.push_tokens]]`（来自 `MEGA_GIT__PUSH_TOKENS*`、外部 `storage-only` 网关中已校验的 `MEGA_PROFILE=gateway` 挂载如 `/etc/mega2/config.gateway.toml`，或经最具体容器绑定挂载解析并验证的自定义 `MEGA_CONFIG` 普通文件；显式设置为空或非法的 `MEGA_GIT__PUSH_TOKENS*` 始终优先并拒收）的 `MEGA_GIT__PUSH_AUTH=token` 并报 `GIT_PUSH_AUTH_CONFLICT`，拒绝在关闭 OCI（`MEGA_OCI__ENABLED` 为空或 `"false"`/`"0"`/`"no"`/`"off"`）时启用 `MEGA_OCI__ACCEPT_USER_TOKENS=true` 并报 `OCI_FLAG_CONFLICT`（需传入 `--set oci.accept_user_tokens=false` 或启用 OCI），严格按 `services.mega2` 作用域校验 `MEGA_MONOREPO__PUSH_POLICY=review`
（防止其他服务的策略配置跨服务泄漏），允许省略 `cedar.policy_path`，并在存在状态路径时核验对应的可读普通文件。
若 Compose 覆写仍写出 `/run/mega2/cedar-policy.cedar`，门控会先把 `$$` 解码为 `$` 再做同样核验；该挂载不会被 `mega2` 加载。自定义 Compose 文件启用 Cedar 时必须显式设置 `MEGA_MONOREPO__PUSH_POLICY: review`。

```bash
./deploy-local.sh --set traces.enabled=true
./deploy-local.sh --set=traces.enabled=true --print-config
./deploy-local.sh --set cedar.enforcement=shadow --print-config
# 需要已存在且可读的 /etc/mega2/team.cedar（file must exist / 文件必须已存在）：
./deploy-local.sh --mode megaui --set cedar.enforcement=shadow \
  --set monorepo.push_policy=review --set cedar.policy_path=/etc/mega2/team.cedar --print-config
```

## 20. OCI、制品与 Git 写策略开关（DL-44）

`options_schema.py` 以强类型登记全部写策略开关，`compose_gen.py` 将解析后的决策渲染进
`mega2` 服务：

| 选项 | 类型 | 默认值 | 渲染变量 |
| --- | --- | --- | --- |
| `oci.enabled` | boolean | `true` | `MEGA_OCI__ENABLED`（完整渲染输出 `"true"` 或 `"false"`；仅镜像 DLWB 覆写层仅在显式设置时注入，未显式设置时保留私密 Compose 配置） |
| `oci.accept_user_tokens` | boolean | `false` | `MEGA_OCI__ACCEPT_USER_TOKENS`（OCI 启用时于完整渲染注入，或在显式设置时注入——即使 `oci.enabled=false`，显式 `false` 仍会输出以清除继承的 `true`，省略则保留继承值） |
| `oci.max_upload_chunk_bytes` | size | `1073741824` | `MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES`（字节值，仅 OCI 启用时注入：完整渲染始终注入，仅镜像 DLWB 覆写层仅在显式设置时注入） |
| `artifacts.enabled` | boolean | `true` | `MEGA_ARTIFACTS__ENABLED`（规范键；旧版 `features.artifacts_enabled` 协同归并至此；完整渲染始终注入，仅镜像 DLWB 覆写层仅在显式设置时注入） |
| `git.push_auth` | enum `token`/`none` | `none`（`storage-only` 本机）/ `token`（`storage-only` `external`）/ 省略（`megaui` review） | `MEGA_GIT__PUSH_AUTH`（仅本机 trunk 显式设置时注入；`external` 网关与 `review` 形态省略） |
| `git.anonymous_access` | boolean | `true`（`local`）/ `false`（`external`） | `MEGA_GIT__ANONYMOUS_ACCESS`（完整渲染在本机作用域注入；仅镜像 DLWB 覆写层仅在显式设置时注入；`external` 网关省略以保留 `gateway.json` 的 `"false"`） |

`oci.max_upload_chunk_bytes` 接受整字节数以及如 `1.5G`、`1GB` 和 `1GiB`
等小数或带单位形式——所有后缀均按大小写不敏感的二进制倍乘解析（`K` = `KB` =
`KiB` = `1024`，`M` = `MB` = `MiB` = `1024²`，`G` = `GB` = `GiB` = `1024³`，
`T` = `TB` = `TiB` = `1024⁴`），有效范围为
`1 MiB`（`1048576` 字节）至 `64 GiB`（`68719476736` 字节），因此 `1G` 解析为
`1073741824`、`64G` 可接受，而 `65G` 或 `1T` 超出 `64 GiB` 上限并以
`INVALID_VALUE` 拒收。兼容拼写 `oci.max_layer_size` 与环境变量别名
`MEGA2_OCI_MAX_LAYER_SIZE` 规范化到 `oci.max_upload_chunk_bytes`。非法单位（如
`1Q`）会在触及任何状态文件或部署目录之前以 `INVALID_VALUE` 拒收，`--non-interactive`
与改写状态路径同样如此（未传 `--confirm-wipe`/`--yes` 的 `wipe` 仍会先报 `WIPE_CONFIRMATION_REQUIRED`）。`oci.enabled=false` 时显式输出 `MEGA_OCI__ENABLED` 为 `"false"`（覆盖
根 Compose 的 `"true"` 默认值）并省略 `MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES`；即使 `oci.enabled=false`，
显式设置的 `oci.accept_user_tokens=false` 仍会输出 `"false"` 以清除私密 Compose 文件中继承的 `"true"`，
而省略 `oci.accept_user_tokens` 则保留继承值（若最终仍为 `"true"`，发布前合并门控会以 `OCI_FLAG_CONFLICT` 拒收）。仅规范键 `artifacts.enabled`
会持久化进 `deploy-state.json`（绝不将 `features.artifacts_enabled` 镜像为显式持久化状态），
对任一拼写执行 `--unset` 均会干净重置为默认值 `true`。

有效形态在 `megaui` 中默认为 `review`、在 `storage-only` 中默认为 `trunk`；
`storage-only` 下设置 `monorepo.push_policy=review` 会以 `CEDAR_POLICY_CONFLICT` 拒收
（与第 18 节一致，因为 `/etc/mega2/config.toml` 将 `git.push_auth` 设为 `"none"`）。
将 `megaui` 切换为 `monorepo.push_policy=trunk` 时，必须同时显式指定 `git.push_auth` 并保持
`ssh.enabled=false`（否则报 `GIT_PUSH_AUTH_CONFLICT`）；当 `git.push_auth` 生效
（`"token"` 或 `"none"`）时，`compose_gen.py` 会输出 `MEGA_GIT__SSH_RECEIVE_PACK: "false"`
以满足 `validate.rs`（`git.push_auth` 要求 `ssh_receive_pack=false`）。完整
`build_model` 渲染会输出 `MEGA_OCI__ENABLED`、`MEGA_ARTIFACTS__ENABLED`、
`MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES`（OCI 启用时）、`MEGA_GIT__ANONYMOUS_ACCESS`
（在 `local` 作用域下）与 `MEGA_OCI__ACCEPT_USER_TOKENS`（OCI 启用时），而仅镜像
DLWB 覆写层（`_wave1d_overlay_feature_model`）会省略未显式设置的 `oci.enabled`、
`oci.max_upload_chunk_bytes`、`artifacts.enabled`、`git.anonymous_access` 与
`oci.accept_user_tokens` 默认值，从而在未显式覆写时保留私密 Compose 文件中的
`MEGA_OCI__ENABLED: "false"`、`MEGA_ARTIFACTS__ENABLED: "false"`、自定义
`MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES`、`MEGA_OCI__ACCEPT_USER_TOKENS: "true"` 与
`megaui` 下的 `MEGA_GIT__ANONYMOUS_ACCESS: "false"`；
在本机 `storage-only` 下，若私密 Compose 设置了 `MEGA_GIT__ANONYMOUS_ACCESS: "false"`
（有效 `git.push_auth=none` + `git.anonymous_access=false`），会在发布前以
`GIT_PUSH_AUTH_CONFLICT` 拒收，除非使用 `--set git.anonymous_access=true` 显式覆写。
`storage-only` 默认保留根 Compose 的 `git.push_auth=none`，
`review` 形态省略 `MEGA_GIT__PUSH_AUTH`。在 schema 校验阶段，显式
`--set git.push_auth=token` 仅支持外部 `storage-only`（`access.scope=external`
且 `deployment.mode=storage-only`，由网关自动预置 `[[git.push_tokens]]`），在
`local` 作用域（或 `megaui` 的 `trunk` 模式）下始终以 `GIT_PUSH_AUTH_CONFLICT`
拒收。本机预置的 `[[git.push_tokens]]`（来自 `MEGA_GIT__PUSH_TOKENS*` 或按最具体容器绑定挂载解析的自定义 `MEGA_CONFIG` 普通文件，忽略未挂载的宿主机路径）须改在私密 Compose 中配置（`MEGA_GIT__PUSH_AUTH: token`），并在安装器中保留 `git.push_auth` 未设置；在发布前合并 Compose 门控阶段，trunk 模式（或 `MEGA_MONOREPO__PUSH_POLICY` 为空的 `storage-only`）下有效 `MEGA_GIT__PUSH_AUTH=token` 若未预置 `[[git.push_tokens]]`（来自
`MEGA_GIT__PUSH_TOKENS*`、外部 `storage-only` 网关中已校验的 `MEGA_PROFILE=gateway` 挂载如 `/etc/mega2/config.gateway.toml`，或按最具体容器绑定挂载解析的自定义
`MEGA_CONFIG` 普通文件，忽略未挂载的宿主机路径；显式设置为空或非法的 `MEGA_GIT__PUSH_TOKENS*` 始终优先）会触发 `GIT_PUSH_AUTH_CONFLICT`。在 `external` 作用域下，
`storage-only` 完整保留 `gateway.json` 中的 `token` / `false` 设置，`megaui`（`review`）保留
`gateway.json` 的 `false` 且不注入 `MEGA_GIT__PUSH_AUTH`（DLWB 覆写文件省略
`MEGA_GIT__ANONYMOUS_ACCESS` 与 `MEGA_GIT__PUSH_AUTH`，显式指定 `git.anonymous_access=true`
或 `git.push_auth=none` 均触发 `GIT_PUSH_AUTH_CONFLICT`）。在 `access.scope=external`
下将 `megaui` 与 `monorepo.push_policy=trunk` 组合使用总是会被拒收（`git.push_auth=none`
在 `external` 作用域下被拒收，而 `git.push_auth=token` 需要仅外部 `storage-only`
才会提供的预置 `[[git.push_tokens]]`）。当有效 `git.push_auth=none` 且 `git.anonymous_access=false`、在 `review` 形态显式设置
`git.push_auth`（`token` 或 `none`）、有效 `git.push_auth`（`token` 或 `none`）与
`MEGA_GIT__SSH_RECEIVE_PACK=true` 组合、trunk 模式下未预置令牌启用 `git.push_auth=token`，
或在 OCI 关闭时启用 `MEGA_OCI__ACCEPT_USER_TOKENS=true` 时，均触发 `GIT_PUSH_AUTH_CONFLICT`
或 `OCI_FLAG_CONFLICT`（传入 `--set oci.accept_user_tokens=false` 或启用 OCI）。当 `database.mode=external` 时，显式设置任意 DL-44 开关
（`oci.enabled`、`oci.accept_user_tokens`、`oci.max_upload_chunk_bytes`、
`artifacts.enabled`、`git.push_auth` 或 `git.anonymous_access`，含兼容别名
`oci.max_layer_size`、`features.artifacts_enabled` 与环境变量别名
`MEGA2_OCI_MAX_LAYER_SIZE`）会在发生任何部署状态改写（`deploy-state.json` 或非敏感产物）前以
`UNSUPPORTED_EXTERNAL_OVERRIDE` 拒收（未显式设置这些开关的外置 PostgreSQL 安装仍可正常通过）。
若既有状态文件在迁移至外置数据库模式前已持久化了上述任一键，可通过
`--unset <key>`（例如 `--unset oci.max_upload_chunk_bytes`）并清除对应的环境变量覆写（如
`MEGA2_OCI_MAX_LAYER_SIZE`）将其恢复为默认值。

```bash
./deploy-local.sh --set oci.max_upload_chunk_bytes=1G --print-config
./deploy-local.sh --set deployment.mode=storage-only --set git.push_auth=none --print-config
```

## 21. MegaUI 自动化选项与 Feishu SSO（DL-28）

`options_schema.py` 新增 10 个 MegaUI / Feishu 选项，并为原先仅 TUI 专属的
16 个 MegaUI 配置项登记显式 `MEGA2_*` 环境变量别名（绝不读取 `AI_API_KEY`、
`SMTP_PORT`、`AUTH_MODE` 等无前缀宿主环境变量），同时支持 Feishu 专用变量
`FEISHU_ENABLED`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`ENTERPRISE_OTP_HMAC_KEY`
以及 `MEGA2_FEISHU_*` / `MEGA2_ENTERPRISE_OTP_HMAC_KEY` /
`MEGA2_MEGAUI_SYSTEM_ADMIN_EMAILS` 别名。向导中的 `DL_*` 选择通过
`compose_gen.state_from_env` 以更高优先级汇入，确保 Schema 默认值或宿主环境变量不会覆写
TUI 选择；向导重跑或清空重建会自动从已保存的 `megaui-next`（或 `megaui-next.env`）恢复
`FEISHU_APP_ID` / `FEISHU_APP_SECRET`，无需手动重新导出；当后续关闭 Feishu 时，
`secrets_mgr.py` 会从 `megaui-next.env` 移除 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 与
`ENTERPRISE_OTP_HMAC_KEY`，同时保留磁盘上的 `$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY`
以便重新开启时延续身份绑定。`compose_gen.dl28_megaui_env`
仅把非 `default` 来源的选项渲染进 `megaui-next`。

由于 `megaui.feishu.enabled=true` 会持久化到 `deploy-state.json`，而
`megaui.feishu.app_id` 与 `megaui.feishu.app_secret` 属于不落盘秘密，因此针对已启用
Feishu 的已保存状态执行非交互式重跑、独立 `wipe` 命令或 `--print-config` 时，必须重新提供
Feishu 凭据（例如通过 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` 或 `--secret-file` /
`--secret-fd`）或传入 `--set megaui.feishu.enabled=false`（与交互式向导重跑/清空重建路径不同，
后者会通过 `dl28_load_saved_feishu_creds` 自动恢复凭据）。

| 选项 | 类型 | 默认值 | 环境变量别名 | 秘密 / 持久化 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `megaui.feishu.enabled` | boolean | `false` | `FEISHU_ENABLED`、`MEGA2_FEISHU_ENABLED` | 非秘密，持久化 | 必须同时提供 `megaui.feishu.app_id` 与 `megaui.feishu.app_secret`，否则报 `FEISHU_CREDENTIALS_REQUIRED`（含 `updates=` 延迟更新路径）。`storage-only` 模式（不含 `megaui-next` 服务）中的归一化：环境变量来源（`env`，即 `FEISHU_ENABLED` / `MEGA2_FEISHU_ENABLED`）与已保存状态来源（`saved`，即 `deploy-state.json`）的 `true` 值会被忽略并在输出和持久化前归一化为未启用的 `false`（不要求提供凭据），而显式 `cli` / `config` / `tui` / `secret-file` / `secret-fd` 来源的 `true` 在缺少凭据时仍以 `FEISHU_CREDENTIALS_REQUIRED` 拒收。 |
| `megaui.feishu.app_id` | string | 未设置 | `FEISHU_APP_ID`、`MEGA2_FEISHU_APP_ID` | `secret`，不落盘 | 由 `secrets_mgr.write_model` 以 `FEISHU_APP_ID` 发布至 `0600` 的 `megaui-next.env`（仅限 `megaui-next`，`secure_compose` 会从内联环境剥离）。 |
| `megaui.feishu.app_secret` | string | 未设置 | `FEISHU_APP_SECRET`、`MEGA2_FEISHU_APP_SECRET` | `secret`，不落盘 | 由 `secrets_mgr.write_model` 以 `FEISHU_APP_SECRET` 发布至 `0600` 的 `megaui-next.env`（仅限 `megaui-next`，`secure_compose` 会从内联环境剥离）。 |
| `megaui.feishu.otp_hmac_key` | string | 自动生成（未设置） | `ENTERPRISE_OTP_HMAC_KEY`、`MEGA2_ENTERPRISE_OTP_HMAC_KEY` | `secret`，不落盘 | 规范的无填充 32 字节 base64url（同时以 `ENTERPRISE_OTP_HMAC_KEY` 发布至 `megaui-next.env`）；非规范或非法输入以 `INVALID_OTP_HMAC_KEY` 拒收。 |
| `megaui.auth.mode` | enum `legacy`/`enterprise` | `legacy` | `MEGA2_AUTH_MODE` | 非秘密，持久化 | 仅在显式配置（`legacy`）、Feishu 启用时强制输出为 `enterprise` 并注入 `AUTH_PROVIDER=feishu`，或显式禁用 Feishu 时输出 `AUTH_MODE=legacy` 与 `AUTH_PROVIDER=""`（当 `megaui.auth.mode` 来源为 `default` 或原本为 `enterprise` 时）以覆盖 Compose 叠加层中继承的 `AUTH_MODE=enterprise`；未启用 `megaui.feishu.enabled=true` 时不允许显式使用 `megaui.auth.mode=enterprise`（非 `saved` 来源会以 `INVALID_VALUE` 拒收），且 Feishu 禁用时的渲染与发布路径会剥离遗留 `AUTH_MODE=enterprise`、`"standard"` 等非法值以及 `AUTH_PROVIDER=feishu`。需要注意，`--print-config` 仍报告未被覆写的 `megaui.auth.mode` 配置项本身（默认为 `"legacy"`），而只要 Feishu 处于启用状态，Compose 渲染即会实际输出 `AUTH_MODE=enterprise`。 |
| `megaui.email.enabled` | boolean | `false` | `MEGA2_EMAIL_ENABLED` | 非秘密，持久化 | 开启 MegaUI 邮件投递（`EMAIL_ENABLED`）。 |
| `megaui.oauth.enabled` | boolean | `false` | `MEGA2_OAUTH_ENABLED` | 非秘密，持久化 | 开启 MegaUI OAuth 登录（`OAUTH_ENABLED`）。 |
| `megaui.sms.enabled` | boolean | `false` | `MEGA2_SMS_ENABLED` | 非秘密，持久化 | 开启 MegaUI 短信投递（`SMS_ENABLED`）。 |
| `megaui.sms.account_id` | string | 未设置 | `MEGA2_SMS_ACCOUNT_ID` | 非秘密，持久化 | 短信服务账号 ID（`SMS_ACCOUNT_ID`）。 |
| `megaui.sms.auth_token` | string | 未设置 | `MEGA2_SMS_AUTH_TOKEN` | `secret`，不落盘 | 以 `SMS_AUTH_TOKEN` 发布至 `0600` 的 `megaui-next.env`（仅限 `megaui-next`，`secure_compose` 从内联环境剥离）。 |
| `megaui.site_name` | string | `"Mega"` | `MEGA2_SITE_NAME` | 非秘密，持久化 | 非默认值时输出 `MEGA_SITE_NAME` 与 `MEGA_WORKSPACE_NAME`。 |
| `megaui.admin_emails` | string | 未设置 | `MEGA2_ADMIN_EMAILS`、`MEGA2_MEGAUI_SYSTEM_ADMIN_EMAILS` | 非秘密，持久化 | 逗号分隔的初始管理员邮箱（`MEGAUI_SYSTEM_ADMIN_EMAILS`）。 |
| `megaui.email_provider` | enum `test`/`smtp`/`resend` | `"test"` | `MEGA2_EMAIL_PROVIDER` | 非秘密，持久化 | 选择 MegaUI 邮件提供方（`EMAIL_PROVIDER`）。 |
| `megaui.email_from` | email | `"noreply@mega2-local.test"` | `MEGA2_EMAIL_FROM` | 非秘密，持久化 | 发件人邮箱地址（`EMAIL_DEFAULT_FROM`）。 |
| `megaui.smtp_host` | string | 未设置 | `MEGA2_SMTP_HOST` | 非秘密，持久化 | SMTP 服务器主机名（`SMTP_HOST`）。 |
| `megaui.smtp_port` | integer（`1..65535`） | `587` | `MEGA2_SMTP_PORT` | 非秘密，持久化 | SMTP 服务器端口（`SMTP_PORT`）。 |
| `megaui.smtp_user` | string | 未设置 | `MEGA2_SMTP_USER` | 非秘密，持久化 | SMTP 用户名（`SMTP_USER`）。 |
| `megaui.smtp_password` | string | 未设置 | `MEGA2_SMTP_PASS` | `secret`，不落盘 | 以 `SMTP_PASS` 发布至 `0600` 的 `megaui-next.env`。 |
| `megaui.resend_key` | string | 未设置 | `MEGA2_RESEND_API_KEY` | `secret`，不落盘 | 以 `RESEND_API_KEY` 发布至 `0600` 的 `megaui-next.env`。 |
| `megaui.google_id` | string | 未设置 | `MEGA2_GOOGLE_CLIENT_ID` | 非秘密，持久化 | Google OAuth 客户端 ID（`GOOGLE_CLIENT_ID`）。 |
| `megaui.google_secret` | string | 未设置 | `MEGA2_GOOGLE_CLIENT_SECRET` | `secret`，不落盘 | 以 `GOOGLE_CLIENT_SECRET` 发布至 `0600` 的 `megaui-next.env`。 |
| `megaui.github_id` | string | 未设置 | `MEGA2_GITHUB_CLIENT_ID` | 非秘密，持久化 | GitHub OAuth 客户端 ID（`GITHUB_CLIENT_ID`）。 |
| `megaui.github_secret` | string | 未设置 | `MEGA2_GITHUB_CLIENT_SECRET` | `secret`，不落盘 | 以 `GITHUB_CLIENT_SECRET` 发布至 `0600` 的 `megaui-next.env`。 |
| `ai.base_url` | url | 未设置 | `MEGA2_AI_BASE_URL` | 非秘密，持久化 | OpenAI 兼容接口地址（`AI_BASE_URL`）。 |
| `ai.api_key` | string | 未设置 | `MEGA2_AI_API_KEY` | `secret`，不落盘 | 以 `AI_API_KEY` 发布至 `0600` 的 `megaui-next.env`。 |
| `ai.model` | string | 未设置 | `MEGA2_AI_MODEL` | 非秘密，持久化 | AI 模型名称（`AI_MODEL`）。 |

已弃用的旧键名 `feishu.enabled`、`feishu.client_id`、`feishu.client_secret` 与
`feishu.otp_hmac_key` 会自动归一化到规范键 `megaui.feishu.enabled`、
`megaui.feishu.app_id`、`megaui.feishu.app_secret` 与
`megaui.feishu.otp_hmac_key`，并执行相同的凭据校验、OTP 密钥校验、不落盘与脱敏规则。由于 `megaui.feishu.app_id` 现为不落盘秘密选项，通过 `--set feishu.client_id=...` 或在 `--config` 中设置 `feishu.client_id` 会以 `SECRET_PLAINTEXT_FORBIDDEN` 拒收；请改用 `--secret-file megaui.feishu.app_id=...`、`--secret-fd megaui.feishu.app_id=...` 或 `FEISHU_APP_ID`。早期版本遗留的 `deploy-state.json` 中若仍持久化有合法字符串 `feishu.client_id`，读取时仍会兼容接纳并在内存中以 `saved` 来源迁移至 `megaui.feishu.app_id`（更高优先级来源仍可覆盖，`--print-config` 会将其脱敏为 `"<redacted>"`，并在下次持久化状态写入时自动丢弃 `feishu.client_id`）。

`compose_gen.build_model` 与 `compose_gen.render_state` 保持纯函数语义，不落盘写入任何文件
（若存在未清理的 `.otp-commit.pending.json` 提交日志，`_dl28_resolve_otp_key` 会在私有目录锁下先执行恢复，若目录只读则拒绝继续）。
在 `prepare` / `commit_*` 阶段（含 `apply_stack` 使用的 `--images-only` 覆写），待目标路径、凭据、已有密钥文件及端口检查通过后，
`compose_gen.py` 在私有目录锁下同时暂存覆写文件与经 `fchmod` 设为 `0600` 的
`$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY`（32 字节 `secrets.token_bytes` 经
`urlsafe_b64encode` 去除 `=` 填充），写入包含 `phase`（`committing` / `rolling_back`）、
双文件预期摘要及经摘要校验且受体积上界约束的旧版 OTP 密钥与覆写文件持久化备份（旧覆写文件保存于
`.otp-commit.prior-override.bak`）的 `.otp-commit.pending.json` 提交日志后再依次替换两个目标文件；
任一步失败（含目录 `fsync` 或替换/回滚中断后的恢复）都会先标记 `phase = "rolling_back"` 并幂等恢复双文件，
待两个输出文件均校验且 `fsync` 完成后才删除日志；`apply_stack` 回滚清单同样纳管
`private/ENTERPRISE_OTP_HMAC_KEY`，并在同一持锁 Python 操作内完成代际比对、恢复/删除、`fsync` 与校验。已有合法密钥文件会被原样复用而不重写，常规 `wipe` 重建可完整保留身份绑定。通过环境变量（`ENTERPRISE_OTP_HMAC_KEY` 或 `MEGA2_ENTERPRISE_OTP_HMAC_KEY`）、`--secret-file` 或 `--secret-fd` 显式传入 OTP 密钥时，则会替换磁盘上已保存的旧密钥。秘密值中的 `$` 会转义为 `$$` 以通过 Compose 插值，
`secrets_mgr.py` 负责将 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`ENTERPRISE_OTP_HMAC_KEY` 与
`SMS_AUTH_TOKEN` 发布进仅限 `megaui-next` 的 `0600` `megaui-next.env`（`secure_compose` 与
`apply_stack` 分别在持久化 `deploy-local.compose.yml` 与 `$GATEWAY_DIR/dlwb-override.yml` 前将其从内联环境剥离），`--print-config`（`options_schema.state_document`）将全部秘密渲染为
`"<redacted>"`，流式 `tui_run` / `dl28_run_stderr_to_log` 与安装日志捕获路径会在写入
`$TUI_LOG` 前基于原始行单次区间匹配，对无引号、单双引号、JSON 字段（含 JSON 字符串转义形式）、自动生成 OTP 密钥、
状态文件来源及重叠秘密值完成脱敏。

在非交互式外置 PostgreSQL 路径（`--non-interactive --set database.mode=external --set deployment.mode=megaui`）中，`secrets_mgr.py`（`_apply_external_compose_overrides` 与 `install_external_from_state`）同样应用 MegaUI / Feishu 覆写，按持锁代际校验与回滚机制管理 `0600` `$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY` 生命周期，并将 Web 秘密发布至 `0600` 的 `megaui-next.env`（同时从 `deploy-local.compose.yml` 剥离内联秘密）。在外置 PostgreSQL 重跑时更新 `WEB_SECRETS` 值会直接发布新值，而不会以 `ROTATION_REQUIRED` 拒收。由于外置 PostgreSQL 路径仅向 `deploy-state.json` 持久化非秘密拓扑元数据（`database.mode`、`deployment.project_name`、`deployment.mode`、`database.external_prebuilt`、`database.sslmode`），只要外置重跑时 `megaui.feishu.enabled` 有效值为 `false`（无论是未重新提供而处于默认 `false`，还是显式设置 `megaui.feishu.enabled=false`），均会清理源 Compose 中遗留的 `AUTH_PROVIDER=feishu` 与陈旧 `AUTH_MODE=enterprise`（或非法 `AUTH_MODE` 值），并从 `megaui-next.env` 移除 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 与 `ENTERPRISE_OTP_HMAC_KEY`，同时保留磁盘上的 `$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY` 以便后续重新开启时延续身份绑定；因此每次非交互式外置数据库运行都必须重新提供 MegaUI/Feishu 输入。

在外置 PostgreSQL 预览或中断发布恢复路径上，若遗留的 v1 版 `$AUTHORITY_ROOT/.install-publish.pending.json` 日志缺少 `publication_id`，且磁盘同时存在已完成的 `.generation.json`（`complete` 为 `true`）与在线的 `deploy-local.compose.yml`（除 `compose_present` 为 `false`、`file_digests` 为空且 `.generation.json` 不含 `publication_id` 的干净遗留 `first-install` 记录外），系统会以 `INVALID_PUBLISH_RECORD`（`"Ambiguous legacy v1 publication record lacks publication_id; refusing automatic reconciliation."`）安全拒收并保持所有在线文件与快照证据原封不动。人工恢复步骤：先备份 `$AUTHORITY_ROOT`，检查 `.install-publish.pending.json`、`.generation.json`、`deploy-local.compose.yml`、`*.env`、`.install-publish.compose.snapshot` 与 `.install-publish.snaps/` 以确认当前实际生效的代际；若在线文件已经是预期的已提交代际，则仅删除 `.install-publish.pending.json`、`.install-publish.compose.snapshot` 与 `.install-publish.snaps` 后重跑；否则先将 `.install-publish.compose.snapshot` 恢复为 `deploy-local.compose.yml`，并将 `.install-publish.snaps/` 中的文件以 `0600` 权限恢复至 `$AUTHORITY_ROOT`，再删除 `.install-publish.pending.json`、`.install-publish.compose.snapshot` 与 `.install-publish.snaps` 并重跑。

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
任何状态写入前以 `TLS_CUSTOM_FILES_REQUIRED` 拒收。交互式向导（不带 `--set` 或 `--config` 参数直接运行 `./deploy-local.sh`）读取同一套已保存状态、
`DL_CONFIG_FILE` / `MEGA2_CONFIG` 配置路径与 `MEGA2_TLS_*` 别名，目前不会导出 `DL_SET_OPS_JSON`。请注意，
`deploy-local.sh` 在自备证书安装过程中不会将 `tls.*` 路径或 `tls.mode` 持久化写入
`deploy-state.json`，因此每次向导安装或重跑（含升级或证书续期）都必须导出 `MEGA2_TLS_*`
环境变量或将 `DL_CONFIG_FILE` / `MEGA2_CONFIG` 指向配置文件后运行 `./deploy-local.sh`，
否则将回退为 `auto-ca` 私有 CA 模式。向 `./deploy-local.sh` 直接传入 `--print-config`、`config show` 或 `--dump-defaults`
仅路由至 `app.py cli` 进行**只读检查**，不会运行 `apply_stack`，也不会执行证书安装或续期。
另外，直接向 `./deploy-local.sh` 传入 `--config` 或 `--set` 覆写参数同样会路由至
`app.py cli` 而不会进入向导 `apply_stack` 的 TLS 安装或续期（但若未配合
`--print-config` 或 `--dry-run`，非交互式的 `database.mode=external` 覆写仍可能通过
`install_external_from_state` 执行外置 PostgreSQL 安装）。TLS 解析会跳过无关的端口角色冲突检查，
因此仅本机或纯存储安装不会被误报为 TLS 配置无效；不过 `dl29_resolve_tls` 在
`apply_stack` 进入 `local` / `external` 分支之前执行，因此非法 `tls.mode`
（`INVALID_VALUE`）以及缺少 `tls.cert_file` 或 `tls.key_file` 设置的
`tls.mode=custom`（`TLS_CUSTOM_FILES_REQUIRED`）即使在 `local` 模式下也会以
失效关闭（fail closed）方式中止，而证书/私钥文件可读性、权限、公钥配对、SAN 与
信任链预检（`custom-preflight` / `custom-gateway`）则在 `external` 模式及直接调用
custom CLI 时执行。
公共 CA 证书的 SAN 仍必须覆盖绑定 IP；
只签给公网 DNS 名的证书通常无法覆盖私有局域网绑定地址。若证书或私钥路径为符号链接（例如 Let's Encrypt `live/` 指向 `archive/` 的链接），请先将真实目标文件复制为非符号链接的普通文件，并提供完整的 fullchain 证书 PEM（而非仅叶证书），因为系统会拒收符号链接且不会联网拉取 AIA 中间证书。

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
| `TLS_KEY_PERMISSIONS` | 私钥权限不是 `0600` 或 `0400`（如含 group/other、执行或特殊权限位）。 |
| `TLS_CERT_INVALID` / `TLS_KEY_INVALID` | 证书或私钥无法解析（含加密私钥）。 |
| `TLS_CERT_KEY_MISMATCH` | 证书与私钥不匹配。 |
| `TLS_CERT_EXPIRED` / `TLS_CERT_NOT_YET_VALID` | 证书已过期或尚未生效。 |
| `TLS_BIND_ADDRESS_INVALID` | 对外绑定 IP 无效。 |
| `TLS_SAN_MISSING` | SAN 未覆盖绑定 IP 或 DNS 名。 |
| `TLS_CHAIN_INVALID` | 证书未通过系统信任库或指定 CA 的 `sslserver` 链校验。 |
| `TLS_PREFLIGHT_MISMATCH` | 暂存或拷贝的 TLS 材料摘要与预检校验摘要不一致；会在激活前拒收。 |
| `TLS_GATEWAY_BUSY` | 另一安装进程或 TLS 网关操作正持有 `install.lock` 或网关锁；请等待其完成后重试。 |
| `TLS_RECOVERY_JOURNAL_INVALID` | `$GATEWAY_DIR/.tls-activation.pending.json` 损坏、缺字段或路径/摘要校验失败；安装将失效关闭中止，不改动 `tls/` 或 Compose 覆写。 |
| `TLS_RECOVERY_FAILED` | 待决激活恢复、备份回滚或版本清理未能校验或对账 `tls/`、`tls-releases/` 或持久化 Compose 覆写（含缺失或冲突的 `--overlay` / `--release` 参数）。 |
| `TLS_ACTIVATION_JOURNAL_MISSING` | 调用 `finalize-gateway` 时不存在待决激活日志（`.tls-activation.pending.json`）。 |
| `TLS_COMMITTED_STATE_INVALID` | `$GATEWAY_DIR/.tls-committed.json` 损坏或包含无效版本字段；版本清理会拒绝执行且不删除任何 `tls-releases/` 版本。 |
| `TLS_ARGUMENT_INVALID` | CLI/API 参数无效或缺失（例如空的 `--gateway-dir`、`--defer-finalize` 缺少 `--durable-dest`、`prune-releases` 缺少 `--overlay` 或非法恢复动作）。 |
| `TLS_COMMAND_UNKNOWN` | 调用 `tls_gateway.py` CLI 时缺少子命令或传入未识别的子命令。 |
| `TLS_MODE_INVALID` | `resolve_tls()` 收到除 `auto-ca` 与 `custom` 之外不受支持的 `tls.mode` 值。 |

`tls.mode=custom` 时完全跳过私有 CA（`$GATEWAY_DIR/ca/`）生成步骤。`custom-preflight`
只校验自备材料并输出 JSON 元数据（证书摘要、SAN、信任链模式、说明性宿主机 `mounts` 字段及临时
`staged_*` 路径），不会写入或激活 `$GATEWAY_DIR/tls/`，也不会创建 `tls-releases/` 版本。
CLI 进程退出时会清理这些临时暂存文件，因此 `custom-gateway` 会独立重新读取并再次校验原始输入。
只有 `custom-gateway` 会写入一个新的不可变版本目录
`$GATEWAY_DIR/tls-releases/`（`key.pem` 权限 `0600`）并激活它。`cert_file` 与 `ca_file`
中的非证书 PEM 块（如证书与私钥合并包中的私钥块）会被拒收，仅把校验通过的证书块写入
`server.crt` 与 `ca.crt`。Nginx 覆写以只读方式
（`:ro`）挂载该版本的 `/etc/mega-tls/server.crt` 与 `/etc/mega-tls/key.pem`。在移开
`$GATEWAY_DIR/tls/` 或替换覆写 JSON 之前，`tls_gateway.py` 会在锁保护下写入并同步同目录临时覆写文件与
经过严格字段校验的持久化待决激活记录（`$GATEWAY_DIR/.tls-activation.pending.json`，
包含版本号、事务 ID、`phase` `activating`/`rolling_back`、显式 `pre_exists`、预期摘要以及持久化目标与旧版备份信息）。
在 `apply_stack` 中，该待决记录会跨越 `custom-gateway` 一直保留到持久化 Compose（`$OVERRIDE_FILE`）
同步并通过 `finalize-gateway` 提交完成之后才删除。常规失败会先标记 `phase="rolling_back"`，
通过先暂存同步再原子替换的方式恢复 `tls/`（绝不在替代版本同步前删除生效 `tls/`），且仅在双方都校验并
`fsync` 后才删除日志；若在激活中途、回滚中途或 `custom-gateway` 刚返回尚未完成持久化发布时发生中断，
重启后在 `install.lock` / 网关锁保护下运行的 `recover-gateway` 会以持久化覆写为准对账恢复，
对残缺或非法日志严格失效关闭，并完整回滚 `tls/` 与覆写文件。已提交版本指针（`.tls-committed.json` 中的
`current` 与 `previous`）仅在网关启动成功提交时更新，因此失败候选回滚后再重试成功不会挤掉上一个
已提交的回滚版本。更旧版本只在网关成功启动后清理，保留当前版本、上一已提交回滚版本，以及仍被
生效覆写引用的路径。

若遇到 `TLS_GATEWAY_BUSY`，请等待正在运行的安装任务结束后重试。若因目录权限或磁盘故障触发
`TLS_RECOVERY_FAILED`，修复宿主机状态后可执行
`python3 -I -B scripts/deploy_local/py/tls_gateway.py recover-gateway --gateway-dir <GATEWAY_DIR>`
（或重新运行 `./deploy-local.sh`）。若损坏的 `.tls-activation.pending.json`
（`TLS_RECOVERY_JOURNAL_INVALID`）或 `.tls-committed.json`（`TLS_COMMITTED_STATE_INVALID`）
阻塞后续安装，切勿盲目删除 `tls-releases/`：请先查看 `$GATEWAY_DIR/deploy-local.compose.yml`
中 Nginx 当前挂载的 `tls-releases/<id>/` 证书与私钥路径，确认 `$GATEWAY_DIR/tls/`
与该有效版本一致（且 `key.pem` 为 `0600` 权限），备份后仅删除损坏的日志/账本文件，再重新运行
`./deploy-local.sh`。每次外部网关启动后都会运行 `prune-releases`（同时覆盖
`tls.mode=custom` 与 `tls.mode=auto-ca`），基于 `.tls-committed.json` 清理已被取代的
`tls-releases/<id>/` 代际，同时保留 `$GATEWAY_DIR/deploy-local.compose.yml`
当前引用的生效代际、任何未释放的进行中预留以及上一已提交回滚代际（`previous`）。切回
`tls.mode=auto-ca` 后切勿手动删除 `$GATEWAY_DIR/tls/`、`$GATEWAY_DIR/tls-releases/`
或 `$GATEWAY_DIR/.tls-committed.json`，因为当前 `auto-ca` Nginx 网关直接从
`$GATEWAY_DIR/tls-releases/<id>/` 挂载叶证书与私钥，且重载与回滚均依赖
`$GATEWAY_DIR/tls/` 与 `$GATEWAY_DIR/.tls-committed.json`。向导回滚快照也会恢复当前 `tls/` 版本。写入 `$TUI_LOG` 的 TLS 成功记录
仅包含证书指纹与有效期（绝不记录私钥路径、暂存私钥路径、SAN 或版本路径）。启动后的 HTTPS
健康检查与汇总输出严格按解析模式分支：省略 `tls.ca_file` 时使用 `curl` 默认系统信任（不传
`--cacert`），提供 `tls.ca_file` 时使用该 CA 证书，仅 `auto-ca` 模式使用 `$GATEWAY_DIR/ca/ca.crt`。
请注意，省略 `tls.ca_file` 时，预检使用 OpenSSL 默认信任库（`SSL_CERT_FILE` / `SSL_CERT_DIR`），
而启动后的 `curl` 健康检查不传 `--cacert`、使用 `curl` 编译内置的 CA 证书包；若宿主机上两者
信任库不一致，可能出现预检通过但健康检查失效关闭（fail closed）并关闭网关的情况。
汇总分别标注叶证书（`tls/server.crt`）以及在提供 CA 文件时的 CA 证书（`tls/ca.crt`），
并给出各自的 SHA-256 指纹。

```bash
# 通过交互式向导安装或续期（使用 MEGA2_TLS_* 环境变量）：
MEGA2_TLS_MODE=custom \
MEGA2_TLS_CERT_FILE=/etc/mega2/tls/server.crt \
MEGA2_TLS_KEY_FILE=/etc/mega2/tls/key.pem \
./deploy-local.sh

# 或通过 DL_CONFIG_FILE / MEGA2_CONFIG 指定配置文件运行向导：
DL_CONFIG_FILE=/etc/mega2/deploy.json ./deploy-local.sh

# 仅用于只读检查（--print-config 不会进入向导 TLS 安装或续期）：
MEGA2_TLS_MODE=custom MEGA2_TLS_CERT_FILE=/etc/mega2/tls/server.crt \
MEGA2_TLS_KEY_FILE=/etc/mega2/tls/key.pem ./deploy-local.sh --print-config
```

## 23. 私有 CA 生命周期、398 天门控与 397 天叶证书（DL-86）

`scripts/deploy_local/py/tls_gateway.py` 负责 `tls.mode=auto-ca` 的生命周期。私有 CA 目录
`ca/` 权限恒为 `0700`（否则 `TLS_CA_DIR_PERMISSIONS`），根证书位于 `ca/ca.crt`，私钥位于
`ca/key.pem` 且权限恒为 `0600`（否则 `TLS_CA_KEY_PERMISSIONS`）。目录内出现冲突的
`ca/ca.key` 条目（含悬空符号链接）时立即以 `TLS_CA_KEY_CONFLICT` 中止；当 `ca/ca.crt` 与
`ca/key.pem` 仅存在其一时以 `TLS_CA_INCOMPLETE` 拒收，绝不静默轮换信任根。`apply_stack` 与
直接调用 `app.py gateway` 都会在创建项目目录、收紧权限（`chmod 700`）、写入 `install.lock`
或创建暂存目录之前先执行只读冲突预检，`ensure_auto_ca` 亦会在网关锁内再次校验。

根路径的祖先目录（例如符号链接形式的 `$HOME` 或 `$MEGA2_DEPLOY_DIR`）会先被解析，再检查
项目目录。从 `secrets/$PROJECT` 向下的符号链接（包括符号链接化的 `tls-releases/`）以及非目录
`tls-releases/` 路径，在 `--dry-run` 预览与正式模式下一律拒绝。`$GATEWAY_DIR/tls/` 内若存在
非托管条目（不在 `server.crt` / `key.pem` / `ca.crt` 范围内，或缺乏 `server.crt` 与 `key.pem`
的无关目录），在预览与正式模式交换之前也会被拒绝，同时保留受支持的 custom-to-auto 切换路径。

若既有的 `ca/key.pem` 权限不是 `0600`（例如经手动修改、由外部创建，或由早期
`deploy-local` 版本配合 macOS LibreSSL 创建），再次运行时以
`TLS_CA_KEY_PERMISSIONS` 拒收，因为组或其他用户可读的 CA 私钥可能已经暴露。确认未泄露后执行
`chmod 600 "$GATEWAY_DIR/ca/key.pem"`，或轮换 CA。dry-run 报告同样的拒绝，并且不会改写该私钥。

任何签发之前都会核验既有 CA 证书与 `ca/key.pem` 配对（否则 `TLS_CA_KEY_MISMATCH`）。系统会
测量 CA 剩余有效期：不足 `398` 天（包括 `remaining_days <= 0` 的已过期 CA）时输出结构化预警 `TLS_CA_EXPIRY_WARNING`（剩余天数、
所需天数与 CA 路径）并以 `TLS_CA_RENEWAL_BLOCKED` 阻断自动续签（如需恢复，请先备份并移除 `ca/` 以在下一次运行时重新初始化信任根，随后向客户端重新分发新的 `ca/ca.crt`），而尚未生效的 CA（`notBefore` 晚于当前时间）则以 `TLS_CA_INVALID` 拒绝；剩余有效期不少于 `398`
天时签发带唯一正序列号的 `397` 天叶证书，先在 `$GATEWAY_DIR/tls-releases/<id>/` 校验完整证书对，
再经同父级暂存目录与 `$GATEWAY_DIR/tls/` 做原子目录交换以完成激活（要求宿主机文件系统与 libc 支持原子目录交换：Linux 为 `renameat2(..., RENAME_EXCHANGE)`，macOS 为 `renameatx_np(..., RENAME_SWAP)`；若不可用则直接以 `TLS_LEAF_CREATE_FAILED` 失败关闭而不降级为非原子替换，读取方不会看到缺失的 `tls/` 目录），
并让生成的 Nginx 网关覆写将 `/etc/mega-tls` 固定挂载到不可变的 `$GATEWAY_DIR/tls-releases/<id>/`
目录；同时部署持有的代际预留会在覆写渲染返回后继续保留，直到 `prune-releases` 提交或显式回滚/释放为止（独立调用 `gateway_overlay` / `app.py gateway` 且预留需在渲染进程退出后继续保留时，调用方必须将 `DL86_GATEWAY_OWNER_PID` 设为存活的宿主进程 PID；未提供时默认绑定渲染进程自身的 PID，渲染进程退出后该预留会被回收），而加锁清理暂存目录仅限带有已验证 `.tls-staging.json` 一次性暂存标记的 `.ca-stage-*`、`.tls-stage-*` 与 `.tls-next-*` 目录，从而避免后续 `ensure_auto_ca` 或 `prune_tls_releases` 调用覆盖、删除或清空在用、已渲染或构建中覆写的挂载源。旧版本（含 `.tls-committed.json` 中记录的旧版无标记自备版本）仅在网关成功启动后配合已提交版本
指针进行清理，保留当前、预留中与上一回滚版本。位于 `tls-releases/` 之外的旧版升级前
`gateway-<id>/tls/key.pem` 文件不会被 `prune-releases` 清理，升级完成后可手动删除。原子目录交换前会先持久化写入 `.tls-auto-ca.pending.json` 恢复记录；提交前若发生异常或中断，回滚路径会先核对磁盘上实际 `tls/` 与被替换代际的摘要是否与 `.tls-auto-ca.pending.json` 一致（即便 `KeyboardInterrupt` 等中断落在原子目录交换刚完成之后，也会恢复旧 `tls/` 证书对并校验摘要通过后再清理日志与暂存目录），若恢复失败或无法确认恢复结果，则保留 `.tls-auto-ca.pending.json` 与双代际目录并阻断后续新签发（`TLS_ACTIVATION_PENDING`）直至恢复完成。其余提交前失败都会恢复先前的 `tls/` 证书对，避免私钥与
证书不一致，并在 CLI 边界返回结构化拒绝码（`TLS_LEAF_CREATE_FAILED` / `TLS_CA_CREATE_FAILED`）。
当 `tls/` 完成交换且父目录 `fsync`（及发布后校验）通过后，新叶证书对即进入持久已提交状态：若随后在删除恢复日志（`unlink`）、父目录 `fsync` 或清理被替换的临时暂存目录时遇到 `OSError`，`auto-ca`
仍返回已提交的 `issued` 结果，并在 `warnings` 中附带 `TLS_CLEANUP_WARNING` 告警（当日志 `unlink` 或父目录 `fsync` 未完成时保留被替换的回滚证书对并附带恢复状态与指引命令，同时后续 `auto-ca` / `recover-gateway` 会在当前 `tls/` 与已提交正向日志的 `expected_new_digests` 一致时完成收尾而不以 `TLS_ACTIVATION_PENDING` 阻塞）。
向导回滚快照也会恢复 `$GATEWAY_DIR/tls/`。

若 `ca/` 已存在但没有 `ca/ca.crt` 与 `ca/key.pem`，且目录非空，dry-run 与正式模式都以
`TLS_CA_INVALID` 拒绝，并保留其中原有内容。

| 拒绝码 | 含义 |
| --- | --- |
| `TLS_CA_KEY_CONFLICT` | 存在冲突的 `ca/ca.key` 条目。 |
| `TLS_CA_DIR_PERMISSIONS` | 既有 `ca/` 目录权限不是 `0700`。 |
| `TLS_CA_INCOMPLETE` | `ca/ca.crt` 与 `ca/key.pem` 仅存在其一。 |
| `TLS_CA_KEY_PERMISSIONS` | `ca/key.pem` 权限不是 `0600`。 |
| `TLS_CA_KEY_MISMATCH` | CA 证书与 `ca/key.pem` 不配对。 |
| `TLS_CA_RENEWAL_BLOCKED` | CA 剩余有效期低于 398 天（含 `remaining_days <= 0` 的已过期 CA，已输出 `TLS_CA_EXPIRY_WARNING` 预警）。 |
| `TLS_CA_INVALID` | CA 目录、证书或私钥不可用，包括尚未生效的 CA（`notBefore` 晚于当前时间）或没有 CA 证书对的非空 `ca/`。 |
| `TLS_CA_CREATE_FAILED` | 创建私有 CA 失败。 |
| `TLS_LEAF_CREATE_FAILED` | 创建、发布或恢复叶证书对失败，或 `tls/` / `tls-releases/` 存在非托管或非目录条目。 |
| `TLS_ROOT_REQUIRED` | 缺少网关根路径。 |
| `TLS_ROOT_INVALID` | 网关根路径存在但不是目录、为文件系统根目录/锚点（或解析后落至锚点），或包含控制字符/非法 UTF-8。 |
| `TLS_COMMAND_UNKNOWN` | `tls_gateway.py` 子命令缺失或未知。 |
| `TLS_ARGUMENT_INVALID` | `tls_gateway.py` 命令行无效。 |
| `TLS_BIND_ADDRESS_INVALID` | 绑定 IP 缺失或无效。 |
| `TLS_DOMAIN_INVALID` | 可选 DNS 名无效。 |
| `TLS_ACTIVATION_PENDING` | 存在 `.tls-activation.pending.json`，或存在未最终完成/处于 `rolling_back` 状态（或现网 `tls/` 与 `expected_new_digests` 不匹配）的 `.tls-auto-ca.pending.json` 待恢复日志；直接调用 `ensure_auto_ca` / `gateway_overlay` 或干跑预览会拒绝执行（向导正式 `apply_stack` 路径会先执行 `recover-gateway` 完成恢复再签发；若正向 `.tls-auto-ca.pending.json` 已提交且现网 `tls/` 与 `expected_new_digests` 一致，则不阻塞后续 `auto-ca` 执行）。 |
| `TLS_RECOVERY_JOURNAL_INVALID` | `.tls-auto-ca.pending.json` 或 `.tls-activation.pending.json` 格式损坏或路径/摘要校验失败。 |
| `TLS_RECOVERY_FAILED` | 待决自动 CA/激活恢复、覆写发布回滚或版本清理未能校验或对账 `tls/`、`tls-releases/`、`.tls-reservations` 或目标覆写文件。 |
| `TLS_FILE_UNREADABLE` | 预留 JSON、`.tls-release.json` 标记、覆写文件或目标路径缺失、不可读、为符号链接或非常规文件。 |
| `TLS_CLEANUP_WARNING` | 在 `tls/` 交换提交后，若后续日志 `unlink`、父目录 `fsync` 或旧目录清理失败而在 `warnings` 中输出的结构化告警；已提交的 `issued` 结果仍予保留。 |
| `UNSAFE_PATH` | 检测到符号链接化的项目目录、`ca/`、`tls/`、`tls-releases/` 或 `.tls-reservations`（或非目录形态的 `.tls-reservations`），或 `tls/` 内存在符号链接/非常规文件。 |

`tls_gateway.py auto-ca --dry-run` 在 CA 缺失时报告 `would-initialize`，既有 CA 有效时报告
`validated`。`./deploy-local.sh --dry-run` 与 `./deploy-local.sh --print-config --dry-run`
对 external `auto-ca` 项目执行同样的只读校验，stdout 仍是一份 JSON 文档，其中
`auto_ca_status` 为 `would-initialize` 或 `validated`。普通 `--print-config` 保持只读，
不会创建项目密钥目录。CLI/Schema 调用请使用 `--dry-run` 或 `deployment.dry_run`；
`MEGA2_TLS_DRY_RUN` 并非 `options_schema.py` 登记的配置项，只是向导 `apply_stack`
中的环境钩子（与 `DL45_DRY_RUN` 并列），用于在任何签发或持久化写入 `ca/` 之前停止并在
stdout 打印相同状态（非 external 或 custom 模式下也会显式打印 `dry-run-noop` JSON 状态行）。
这些预览路径都不会写入 `ca/`。

```bash
python3 -I -B scripts/deploy_local/py/tls_gateway.py auto-ca \
  --root ~/.mega2/secrets/mega2 --bind 192.0.2.10 --dry-run
```

#### NDJSON v1 事件总线（DL-11）

单一 Python 写者分配从 1 开始且不间断的非布尔整数 `seq`，以及 `schema_version` 1、UTC `ts`、不可变的 `run_id` 和有限数值 `elapsed`。每条记录还要求非空字符串 `phase`、`event`、`status` 和 `message`。`total` 为 JSON 整数或 null；缺少 Content-Length 时为 null，只有 `total` 已知才写 `percent`。`NaN` 和无穷大在 `seq` 前进之前被拒绝。嵌套的 dict 和 list 的值以及映射键都会脱敏；若键脱敏后撞上保留名或已有键，则拒绝写入。字段入队或追加前，每个长度至少为 4 的已登记秘密都会在原文以及每一层百分号解码上匹配。`+` 转空格只作为额外视图，从不替代普通百分号解码，因此秘密自身含有 `+` 或 `%` 时仍能匹配 `%2B` 或 `%25` 这类单次编码。同一走过程也会脱敏 `password`/`passwd`/`secret`/`token`/`api_key`/`access_key`/`bearer` 赋值、`https://user:secret@host` 用户信息以及 `postgres://` URL。字段末尾的真前缀或开头的真后缀（包括秘密或其百分号编码的不完整 `%` 转义）会被掩盖，因此拼接各字段也不能还原该值。在本切片中，短于 4 个字符的 `--secret-file` 值以 `SECRET_TOO_SHORT` 拒绝且不以明文保存；安装器保留自己的凭据规则。归档路径为 `$DEPLOY_DIR/secrets/$PROJECT/deploy-local.log`（`MEGA2_DEPLOY_DIR`，默认项目 `mega2`）。目录先创建并 `fchmod` 为 0700，再打开 0600 文件。不完整的行尾在排他锁下被截断到上一个换行符，短写失败后也是如此，然后才追加下一条。`--events` 和 `--json` 在重复选项检查之后走这条预检。非交互的 `--mode` 加上恰好一个 `--secret-file`、且没有安装器自有旗标时，若 Docker 不可达则把 `secret_resolved` 和 `DOCKER_UNREACHABLE` 写入该日志；若 Docker 可达则不写任何内容，以便安装器继续。`--yes`、`--set`、`--unset`、`--config`、`--secret-fd`、`--confirm-wipe`、`--regenerate-secrets`、`--accept-drift`、`--accept-image-drift` 以及重复的 `--secret-file` 都不会被这条预检截获。缺少操作数或操作数本身像选项（例如 `--project --dry-run`）会在创建任何目录或探测 Docker 之前被拒绝，重复的 `deploy` 词元同样被拒绝。`--print-config` 仍走只读导出，不会打开日志或探测 Docker。没有 `--dry-run` 的 `--events` 在预检日志写好后仍以退出码 2 拒绝现场部署。

#### 事件通道与 10 Hz 降级（DL-55）

`--events` 和 `--json` 只把 NDJSON v1 写到 stdout，人类可读文本写到 stderr。NDJSON 记录立即写出。人类可读重绘（包括交互式 `tui_spinner` 以及最终的 `close()` 排空）不超过 10 Hz：spinner 的节拍为 100 ms，每个被强制画出的帧都会先等满该间隔的剩余时间，而不会在同一时刻把先前排队的帧一次性刷出。只有 `progress()` 产生、且阶段与种类都相同的连续帧才会合并。普通的 `ok`、`note`、`warn` 和排障行即使事件名相同也会保留。终态、错误和阶段变化帧会保留，并在后续节拍、`flush_ui()` 或按节拍排空的最终 `close()` 中按顺序画出。排队中的帧没有后台定时器；长时间静默的调用方（例如后续下载卡）必须调用 `flush_ui()` 或 `close()` 才会把它画出来。宽度小于 60 列、`NO_COLOR`、`TERM=dumb` 或非终端时使用纯文本输出。即使终端宽于 60 列，`NO_COLOR` 也会选择这种纯文本 shell 模式。纯文本会去掉 ANSI、CSI（含 `>` 与冒号参数）、OSC、nF（例如 `ESC ( B`）、DCS/SOS/PM/APC 以及 C1 控制，shell spinner 也不再发送隐藏光标或擦除控制。这些控制序列会在最终秘密检查之前去掉，包括秘密被 SGR 跨块拆开的情况，因此显示为 `<redacted>`。短于 8 个字符的已接受秘密值同样被覆盖。最终 stderr 写入失败时仍会关闭私有日志描述符。换行按东亚显示宽度计算；未设置 `COLUMNS` 时测量 stderr 终端宽度，并且不把一个宽字符切成两半。失败任务的日志尾行会先去掉转义再按终端宽度折行。stderr 和 0600 日志都显示 `<redacted>`。
#### 下载与拉取规划（DL-12；DL-126 钉定生命周期）

`sh_10_wizard.sh` 不在本卡片范围内。它仍然用 `curl` 下载 Compose 模板，并仍然在 `docker compose up` 内部拉取镜像。新命令不会替换这条路径。

`./deploy-local.sh download --url <url> --dest <file>` 通过排他锁和同级 `.part` 文件传输。进度事件不包含 URL 查询或片段，因此不会出现 `X-Amz-Signature`。`expected_length` 和 `Content-Length` 都会检查，包括 0。空正文或不是映射的正文会在 `os.replace` 之前拒绝，原目标文件字节保持不变。下载结束后锁文件会被删除。

`./deploy-local.sh download plan-pull --images <image> --services <image=service> --policy <always|missing|never> --pinned <file> --local <file>` 输出 JSON 计划而不运行 Docker，`plan_pull` 保持无副作用。DL-126 的生命周期消费者是参数相同的 `./deploy-local.sh download up`：经 `sh_30_tui.sh` 的 download 分发进入 `download_pull.py` 的 `execute_pinned_up`，实际执行计划并输出 Compose argv；任一 pull 失败时不会继续 `up`。

`docker compose pull` 收到的是 Compose 服务名，不是镜像引用。`--candidate <file>` 为摘要优先的候选 compose 加上 `-f <file>`，其中服务镜像固定为 `@sha256:<digest>`，委托 pull 仍按服务名执行。`platform_digest` 只接受 `RepoDigests` 里的 `sha256`，拒绝单独的镜像 `Id`。本地映射记录了 `platform` 时，另一平台的本地镜像不算已存在。没有 `--policy` 的旧 Compose 会保留已存在的本地镜像，并在 `never` 且本地缺失时拒绝；兼容回退省略 `--policy` 与 `--platform`，直接执行 `compose pull <service>`，与 Compose v5.5 仅接收服务名的 pull 一致。

每张镜像只有在具有真实 `sha256:` 摘要、`drift` 明确为 false 且本地存在时才独立标记为 `omit-pull`。只有全部镜像均为 `omit-pull`（`all_matched`）时，生命周期才零次调用 `compose pull`，并执行 `docker compose up -d --pull never`。混合集合中，匹配的 pin 保持省略，缺失或漂移的服务分别 pull，且不使用全局 `--pull never` 旁路。下载路径经排他 `.part` 锁流式输出有界进度并校验预期长度与响应长度；服务 pull 重试 3 次，且从不删除容器。交互式 `sh_10_wizard.sh` 安装器不在 DL-126 写集内，其自身的 `docker compose up` 路径保持不变。

## 24. 部署权威清单

## 24. 部署权威清单与镜像钉定

### 持久化权威清单（DL-15）

`deploy-local.sh` 将唯一可变权威决策记录保存于 `$AUTHORITY_ROOT/deployment-manifest.json`（位于 `0700` 项目目录内的 `0600` 文件）。清单包含 `schema_version: 1`、`deployment_id`、绑定的 `project` 与 `authority_root`、单调递增的 `authority_tx_id`、`generation`、`challenge_state`、`active_grant`、`maintenance_fence` 与 `pinned_images`。任何写入前都会拒绝明文凭据：出现凭据型键名或带口令的 DSN 时报 `MANIFEST_PLAINTEXT_CREDENTIAL`，原清单保持不变。

所有清单写入统一经 `sync_manifest_durable`：新内容先写入私有临时文件并 fsync（macOS 使用 `F_FULLFSYNC`），随后 `os.replace` 替换目标，再对父目录执行 fsync。替换前会先写入私有 `.manifest-sync-pending` 标记。若 `os.replace` 之后父目录 sync 失败，本次写入报 `MANIFEST_DIR_SYNC_PENDING`，此后 `inspect_local_write_authority` 会以 `MANIFEST_DIR_SYNC_REQUIRED` 阻断全部不可逆操作，直到重启后再次调用 `sync_manifest_durable(manifest_path)` 补完耐久落盘并清除标记。

### 运行态锁容器与双锚（DL-15）

`sh_10_wizard.sh` 仍然用自己的 `up` 启动栈。`./deploy-local.sh watch` 是单独的命令。公开入口经 `sh_30_tui.sh` 适配器重入，与 `download` 使用同一条 handoff。它在 `docker compose up -d` 之前先采集 `ps --all` 基线，然后轮询 `ps --all`。`up` 非零退出、任一服务为 `Failed`、必需服务仍为 `Unknown` 或等待中、到达截止时间，或进程组无法回收时，返回非零。`up` 干净退出时，只要 `depends_on` 条件尚未满足，观察就不会结束。`up` 退出后再做一次 `ps`，然后才计算最终结果。`--timeout` 以秒计（默认 `600`），`--interval` 是轮询间隔秒数（默认 `1`）；例如 `./deploy-local.sh watch --timeout 90 --interval 0.5`。同一个绝对截止时间覆盖 `config`、基线 `ps`、后续每次 `ps` 与睡眠。

`--depends` 接受一个 JSON 文件路径，内容是服务到依赖的映射。省略时必须能读取渲染后的 `docker compose config --format json` 的 `depends_on`。配置失败、为空或不可解析都会失败关闭，绝不启动 `up`。基线 `ps` 非零退出或 JSON 畸形时，同样在 `up` 之前失败，并仍然发出 `diagnostics.order`。每个服务一经观测就按精确容器 ID 匹配。显式钉定的 ID 不会被另一个 ID 替换。已发现的 ID 只有在恰好一个带 ID 的替换行时才切换。没有 ID 的行记为 `Unknown`。`up` 前基线只记录已经处于终态的容器 ID。旧的 `exited` 行仅在同一次观测未变化时保持 `Created`。一旦该 ID 被看到在运行，或其启动/结束身份发生变化，之后的退出就是现场结果：`website-db-init` 退出 0 为 `Completed`，`rustfs-init` 退出为 `Failed`。矩阵状态包括 `Running`、`Running/Healthy`、`Completed`、`Failed`、`Created`/`Restarting`（等待中）与 `Unknown`。等待帧只在阻塞对象变化时发出，阻塞解除时发出 ready 迁移。

任何非零返回之前都会给出诊断，包括超时、取消、基线 `ps` 失败与畸形 `ps` JSON。`diagnostics.order` 把根因阻塞排在下游服务之前：当 `mega2` 等待不健康的 `postgres` 时，先读 `postgres` 行。取消时保留最后一次观测矩阵和已捕获尾部。超时、SIGINT、SIGTERM 或 SIGHUP 时，`up` 会话与每个受跟踪探测进程组（包括超时的 `config` 或 `ps` 的子孙进程）都会被终止，仍存活再 `SIGKILL`。`--secret-file KEY=PATH` 可重复；每个值至少四字节且全部登记。输出按增量 UTF-8 解码并经流式脱敏。诊断尾部取自已经脱敏的流，包含最终 flush，然后才截到 64 KiB，因此截断不会在 NDJSON、stderr 或持久日志里露出秘密后缀。`--project`、`--compose-file`、`--events` 和 `--log-dir` 分别选择项目、compose 文件、NDJSON 和 0600 日志。此命令不会修改 `sh_10_wizard.sh`。

#### 单页配置总览（DL-14）

`./deploy-local.sh hub` 在同一屏展示八个分区：部署、镜像、数据路径、端口、访问与功能、数据库、产品与登录、秘钥。公开入口经与 `download`、`watch` 相同的 `sh_30_tui.sh` handoff 重入；`sh_00_base.sh` 接受 `hub`，因此该命令可达。每一行都显示有效来源（`default`、`saved`、`config`、`env`、`cli` 或 `tui`）和可安全显示的值；秘密值显示为 `<redacted>`。读取的是安装器同一个状态文件（`config_loader.resolve_saved_state_path`）。加载时对实际读到的字节计算修订。文件损坏、路径不可读或路径是目录都会打印 `state load failed`，拒绝保存和凭据写入，并以非零退出。`quit` 只在真正编辑后写入。状态文件锁一直持有到修订核对、保存和修订刷新结束，避免另一个 hub 静默替换文件。加载失败或并发写入都会报告。非法 `COLUMNS` 回退为 80。hub 在会话期间关闭终端回显，并由自身写出普通命令字符，避免提前键入的秘密被终端回显。秘密输入不会写回屏幕。会话被中断时恢复原来的终端标志。EOF 或 Ctrl-C 时若有未保存编辑，会打印警告且不报告成功。

屏幕列出双语控制：`search`、`port`、`secret`、`quick` 和 `quit`。`search <query>` 在字符到达时过滤，回车后再列一次。查询包括 `端口`、`端口冲突`、`数据库密码`、`对象存储`、`短信`、`日志`、`飞书`、`证书`、`存储`、`管理员`、`邮件` 和 `gateway port`。`port <key> <port>` 只接受真正的端口选项键。`ssh.port` 在占用探测前按作用域解析为外部的 `ports.gateway_ssh` 或本地的 `ports.mega2_ssh`。探测使用该绑定的实际绑定地址和主机端口。只有 `EADDRINUSE` 算占用；其他绑定错误不算冲突。角色之间的端口冲突会写出另一个角色，并保持状态不变。再次输入当前端口不算冲突。

本卡已交付的 `app.py` Python 写入口——`wipe`、external 安装与非 dry-run 的 `regenerate`——会先获取运行态沙箱锁容器 `mega2-lock-${project_name}`，再持有项目 flock `$AUTHORITY_ROOT/.lock`。交互式 `sh_10_wizard.sh` 路径不在本卡写集内，本文不宣称这些 shell 调用已被守卫。项目目录以 `0700` 创建并保持。会话使用注入的环境以及已解析的 `deployment.deploy_dir`（含 `--set deployment.deploy_dir=...`），而不是只从 `MEGA2_DEPLOY_DIR` 重新推导根目录。锚点镜像由 `resolve_anchor_image` 按已解析的部署镜像顺序解析：既有 `mega2-auth-${project_name}` 容器经探测可用的镜像，然后依次为 `nginx`、`redis`、`postgres`、`mega2` 中首个本地存在且提供 POSIX `/bin/sh` 与 `sleep` 的部署镜像；仅在首次部署且本地均无镜像时才拉取。`command -v sleep` 的否定结果会改试下一镜像。全部候选均为 distroless，或探测镜像无法运行 `/bin/sh` 与 `sleep` 时，以 `ANCHOR_IMAGE_UNSUPPORTED` 失败关闭。会话进入失败时会释放 daemon 锁与 flock，但 `LOCK_IDENTITY_MISMATCH` 会保留身份不符的锁容器。

写入口会获取运行态沙箱锁容器 `mega2-lock-${project_name}`，其锚点镜像由 `resolve_anchor_image` 按以下顺序解析：显式 `--anchor-image`、既有 `mega2-auth-${project_name}` 容器的镜像，然后依次为 `nginx`、`redis`、`postgres`、`mega2` 中首个本地存在且提供 POSIX `/bin/sh` 与 `sleep` 的部署镜像；首次部署本地均无镜像时只读拉取目标部署镜像。全部候选均为 distroless 时以 `ANCHOR_IMAGE_UNSUPPORTED` 失败关闭。

锁容器以 `--restart=always --network none --read-only --cap-drop ALL --security-opt no-new-privileges --memory 16m --pids-limit 8` 与归属标签（`com.mega2.lock_token`、`com.mega2.owner_host_id`、`com.mega2.owner_boot_id`、`com.mega2.owner_pid`、`com.mega2.owner_pid_starttime`、`com.mega2.authority_root`）运行，绝不附加 `com.docker.compose.project` 标签。`docker run` 返回 64 位十六进制容器 ID 后立即 inspect，确认 `State.Running == true`、`RestartPolicy.Name == "always"` 且 `com.mega2.lock_token` 一致；身份不符时以 `LOCK_IDENTITY_MISMATCH` 失败关闭且不删除容器。

发生碰撞时，仅当归属主机相同且内核证实持锁进程已退出（boot id 变更、PID 消失或 PID starttime 改变）时，才按精确 64 位十六进制容器 ID 删除旧锁。同机存活或 `SIGSTOP` 暂停进程，以及远端主机（`DOCKER_HOST`）持有的锁，分别以 `LOCK_HELD`、`LOCK_REMOTE` 失败关闭；远端死锁只能由运维显式执行 `deploy-local.sh authority unlock --lock-id <id> --lock-token <token>` 释放。Docker daemon 不可达时以 `DAEMON_UNREACHABLE` 失败关闭且零写入。

第二个锚点是常驻容器 `mega2-auth-${project_name}`，只读挂载带标签的卷 `mega2-auth-${project_name}` 到 `/var/run/mega2-authority-pin`。创建过程是受私有 `0600` `.claim-intent.json` 保护的首认状态机（意图文件先于任何 Docker 对象写入，且仅在清单耐久落盘后删除）：`Prefix 0a` 干净创建容器与卷；`Prefix 0b` 在已有带标签卷上补建容器；`Prefix 0c` 启动已停止的匹配容器；`Prefix 1` 为已运行双锚补写清单。若存在未标注或异主标签的 `mega2-auth-${project_name}` 卷，或在无清单、无首认意图时发现双锚，则以 `AUTHORITY_CONFLICT` 失败关闭，并按原样保留原卷。

### 只读预检与纳管提交分离（DL-15）

所有写入口均先调用按操作索引且严格只读的 `inspect_local_write_authority(manifest, op, read_only=True)`。它绝不写 `.claim-intent.json`、绝不创建 `mega2-auth-*`、绝不改写清单，返回 `v1_ready`、`adopt_legacy`、`adopt_schema0` 或 `resume_claim_intent`，或按状态机错误失败关闭。普通写操作（`deploy`、`start`、`rebuild`、`backup`、`restore`、`update`）放行洁净活跃态与 `cutover_committed`，阻断未决或冻结态（`active_grant != null`、`cutover-frozen`、`migrated-out`、`revoke_unfreezing`、`PENDING`、`committing`、`REVOKED`）。只读操作（`status`、`update_check`、`show_grant_pubkey`）在全态均放行。

`quick` 或 `确认` 先保存编辑后的状态，然后启动一次真实部署。安装器是已构建的 `deploy-local.sh` 时，hub 在终端里驱动交互向导并接受默认菜单答案，从而执行 `apply_stack`。测试用的桩安装器仍接收 `--non-interactive --yes`。安装器非零退出会被打印并传播。安装器失败时 hub 不报告成功。

`secret [key]` 在提示前检查键。支持的键是 `secrets_mgr.BINDINGS` 中的托管服务凭据、它们的 schema 别名，以及 `secrets.push_token`。其他秘密行，包括 `test.password` 和外部数据库 URL，会在任何隐藏提示之前被拒绝。完整的托管代际存在之前拒绝写入，因此首次设置密码不会生成残缺的 `postgres.env`。代际存在后，hub 在安装锁下更新每一份共享副本；修改 `database.password` 时重写数据库 DSN；若后续写入或 `saved_values` 检查失败，则回滚所有触及的文件。安装器必须接受更新后的凭据库。已经初始化进正在运行的 PostgreSQL 卷的密码，仍需安装器的 `--regenerate-secrets` 轮换；hub 只保持已存储代际一致，并不声称已经改动现场数据库密码。空输入保留原凭据。`HUB_SECRET_FILE` 仍作为测试专用的目标路径覆盖。

仅当调用方全部只读预检通过后，`commit_local_write_authority_adoption` 才执行纳管（`inspect_local_write_authority` -> `.claim-intent.json` -> `mega2-auth-*` 卷与容器 -> `deployment-manifest.json` -> 删除意图）。`DL-06` `schema=0` 部署即使经 `wipe --confirm-wipe` 清空业务容器与卷，仍保留 `.mega2-scope.json` 与绑定归属标记 `.mega2-owner-{role}-{sha256(realpath)[:12]}.json`，下一次入口据此按 `adopt_schema0` 校验全部标记并升级纳管为清单 `v1`。

## 24. 耐久权威清单 v1（DL-15）

权威根是 `$DEPLOY_DIR/secrets/$PROJECT`。其中唯一可改写的决策记录是 schema 版本 1 的 `deployment-manifest.json`。每次改写都经过 `sync_manifest_durable`：写入私有临时文件，同步该文件，以 `0600` 把 `os.replace` 落到 `deployment-manifest.json`，再同步父目录。macOS 上文件和目录同步使用 `F_FULLFSYNC`，失败时回退到 `fsync`。若 `os.replace` 之后父目录同步失败，`.manifest-sync-pending` 会保留。之后不带新文档的 `sync_manifest_durable` 会重新同步已发布的文件和目录，并清除该标记。对账完成前，所有不可逆写入都以 `MANIFEST_DIR_SYNC_REQUIRED` 拒绝。目录同步再次失败时，同一阻断继续有效。`./deploy-local.sh manifest reconcile` 完成这次耐久写入。对账拒绝不存在的项目目录，既不创建该目录，也不创建 `.lock`。

清单不保存明文口令。凭据键（包括 `REDIS_PASS`），或键名为凭据名的赋值，都以 `MANIFEST_PLAINTEXT_CREDENTIAL` 拒绝，原文件字节保持不变。`pinned_images` 只接受角色字符串，或字段仅为 `image`、`digest`、`id`、`platform`、`reference` 的对象。

当首认意图仍处于 `phase: claiming`（`.claim-intent.json` 存在）且 `mega2-auth-${project_name}` 卷存在但缺少 `com.mega2.authority_schema` 标签时，无论是 `Prefix 0d`（匹配的 `mega2-auth-${project_name}` 容器仍挂载该无标签卷）还是 `Prefix 0e`（容器已被 prune，只剩孤立无标签卷），均以 `AUTHORITY_UNPROVEN_VOLUME` 失败关闭。`deploy-local.sh` 在这两种情况下绝不自动执行 `docker volume rm`，并完整保留卷内容；请只读核对卷内无他主数据后由运维手动删除，或改用不同的 `-p` 项目名避让。

所有写入与运维入口在获锁后先执行残留围栏守卫。遗留的 `*-fence-state.json`（`backup-fence-state.json`、`update-fence-state.json`、`restore-fence-state.json`、`pre_freeze_state.json`）、孤立的 `$AUTHORITY_ROOT/rollback-compose-*.yml` 或 `candidate-compose-*.yml` 文件，以及孤立的 `mega2-rollback/<project>/*` 或 `mega2-candidate/<project>/*` 镜像标签，一律报 `RESIDUAL_FENCE_STATE` 并零写盘退出。只有对应入口才可合规重入自身围栏态（例如 `update` 对应 `update-fence-state.json`，`migrate*` 对应 `pre_freeze_state.json`）。崩溃重入按持久化的 11 字段快照恢复 `restart_policy`、`max_retry_count`、`was_running` 等原始值，绝不把中断运行留下的 `restart=no` 屏障误当作原策略。

写入口用 `resolve_anchor_image` 选择锚镜像，并以 `--restart=always` 启动运行态锁容器 `mega2-lock-${project_name}`。只有该容器正在运行且重启策略为 `always` 时，锁才被接受。耐久双锚是运行中的 `--restart=always` 容器 `mega2-auth-${project_name}`，以及同名带标签卷，只读挂载到 `/var/run/mega2-authority-pin`。纳管完成后，`authority-compose.override.yml` 记录 `mega2-auth-${project}:/var/run/mega2-authority-pin:ro` 和 `external: true`。安装器把该文件附加到 `docker compose`，因此渲染后的 mega2 服务会声明这个只读钉挂载。

`inspect_local_write_authority(manifest, op, read_only=True)` 是纯只读检查。它按 `op` 索引并核验双锚，不创建文件或 Docker 对象。只有调用方的全部只读预检通过后，才运行 `commit_local_write_authority_adoption`。首次认领先写 `.claim-intent.json`，再创建双锚。`Prefix 0a` 只有意图，`Prefix 0b` 是带标签卷，`Prefix 0c` 是已停止的权威容器，`Prefix 1` 是双锚已在但尚无清单。续认保留意图中的 `deployment_id`。清单提交后，同一 id 的残留意图会被删除。冲突的本机权威记录在检查阶段就被拒绝，不会先写出意图或 Docker 锚。续认只接受与进行中意图一致的本机记录。权威根按 `realpath` 比较，因此符号链接与其目标指向同一部署。

标记为 `schema=0` 的 `DL-06` 部署，只有在 `.mega2-scope.json` 和 bind 归属标记仍与现场磁盘一致时才被纳管。已停止的旧部署依据磁盘证据纳管：列出的凭据或 Compose 文件，或在没有 Compose 文件时的任意 `*.env`。若 Compose 文件声明了不同的项目名，该磁盘证据被拒绝。正在运行的旧部署或 `schema=0` 部署还必须通过 DL-33 现场探测。探测会合并 `secrets_mgr.saved_values`，从而使用已安装的 `database.password`；选项 schema 里的该口令是空的。外置 PostgreSQL 栈没有本地 postgres 容器，因此探测改用只读外置校验，而不调用 `live_probe`。

`wipe` 保留权威锚和范围标记，以便之后的部署仍能纳管留下的 `schema=0` 证据。清卷，包括交互向导里执行 `docker compose down -v` 的路径，都会进入写权威会话。待同步标记或冻结的 challenge 状态会在删除卷之前拒绝清卷。v1 清卷还会拒绝 `com.mega2.authority_root` 指向另一部署的业务卷，并且不会调用清卷 runner。`--regenerate-secrets` 在取锁之前解析项目，包括旧的默认项目；若持锁期间解析结果变化，再生成停止。外置安装在纳管前执行完整的只读存储与凭据预检，包括 `_inspect_external_dry_run_storage`，`--unset` 键仍会进入安装持久化步骤。`manifest reconcile` 和写会话把缺失的 `ps` 视为未知进程证据，而不是抛出异常。

`deploy-local.sh status`（亦即 `manifest status`）在不写盘的前提下实时比对现行容器与 `deployment-manifest.json`。对每个已钉服务输出精确分类：`in_sync`、`pinned_image_missing`、`current_tag_missing`、`current_tag_redirected`、`container_missing`、`image_id_drift` 或 `config_ref_drift`，并附已钉镜像 ID 与现行容器镜像 ID。

`deploy-local.sh authority repair` 会审计全部现存权威产物（清单、`.mega2-scope.json`、绑定归属标记、`.mega2-authority.json`、首认意图、`mega2-auth-*` 卷与容器标签）的 `(deployment_id, authority_root)` 是否一致。仅当全部产物零冲突一致时，才重建运行态 `mega2-auth-${project_name}` 容器及其带标签卷；任何冲突均报 `AUTHORITY_CONFLICT`，修复次数与写操作均为 0。

`deploy-local.sh authority unlock --lock-id <64 位十六进制 ID> --lock-token <64 位十六进制令牌>` 先核对精确容器 ID 与 `com.mega2.lock_token` 标签，再按 ID（绝不按名称）删除锁容器。若锁属于本机且 PID 仍存活（包括被 `SIGSTOP` 暂停的进程），以 `LOCK_HELD` 拒绝；令牌不符以 `LOCK_TOKEN_MISMATCH` 拒绝且不删除任何对象。

### 首次部署摘要先拉与项目专有镜像标签（DL-87）

首次部署尚无 `pinned_images` 时，`deploy-local.sh` 绝不对共享浮动 `:latest` 执行 `docker compose pull`。对每个服务先解析目标平台不可变 `<repo>@sha256:<digest>`（经 registry 解析器；`missing` 策略可保留本地已存在的安全目标，`always` 必查远端摘要），写入私有 `0600` 的 `$AUTHORITY_ROOT/candidate-compose-<tx_id>.yml` 固定 `image: <repo>@sha256:<digest>` 与 `pull_policy: missing`，仅通过该候选 compose 拉取。拉取得到的镜像 ID 随后打为项目专有标签 `mega2-active/<project>/<service>:current`，并删除过渡候选 compose 文件。

随后原子写出 `0600` 的 `$AUTHORITY_ROOT/pinned-images-override.yml`，每个运行时服务一项：

```yaml
services:
  mega2:
    image: mega2-active/<project>/mega2:current
    pull_policy: never
```

清单在 `manifest.pinned_images[service]` 记录原始 `image_ref`、解析得到的 `image_id`、摘要与 repo digest。整个首次部署流程绝不改写或重打宿主共享浮动 `:latest` 引用，只会创建或移动 `mega2-active/<project>/<service>:current` 标签。

当已钉服务列表与配置 `image_ref` 全部一致时（即使同 daemon 下另一项目刷新了 `:latest`，或用户传入 `deploy --pull always` / `--pull missing`），`deploy-local.sh` 会跳过显式 `docker compose pull`，把传给每次 `compose up` 的 CLI 参数统一下调为 `--pull never`，并挂载 `-f $AUTHORITY_ROOT/pinned-images-override.yml`。`deploy`、`start`、`rebuild` 子命令均在操作表中登记，并统一下调为 `--pull never`；已钉部署不会残留任何启用拉取的显式参数。

### 镜像漂移守卫与项目标签补回（DL-120）

任何拉取或容器变更之前，常规入口（`deploy`、`start`、`rebuild`）都会将配置镜像引用与 `manifest.pinned_images` 比对。若已钉服务的配置 `image_ref` 相对已钉 `image_ref` 发生漂移且未传入 `--accept-image-drift`，入口会在触碰 registry 或 Docker 之前以 `IMAGE_DRIFT_BLOCKED` 失败关闭。在 `DL-77` 开放 `update` 之前，错误文案仅提示 `--accept-image-drift`，绝不误导调用被禁用的 `update` 命令。

若配置引用一致，但本地项目标签 `mega2-active/<project>/<service>:current` 被剪除，`deploy-local.sh` 会依据本地尚存的 `pinned_image_id` 就地补打 `mega2-active/<project>/<service>:current`。补回全过程绝不检查、移动或重打宿主共享浮动 `:latest` 标签。若 `pinned_image_id` 本身也已被剪除，则以 `PINNED_IMAGE_MISSING` 失败关闭，并给出不可变摘要恢复指引 `docker pull <repo>@sha256:<digest>`，绝不自动拉取。

若本地 `:current` 标签存在但指向的镜像 ID 与 `pinned_image_id` 不同，且未传入 `--accept-image-drift`，同样以 `IMAGE_DRIFT_BLOCKED` 拒绝。

### 漂移授权重钉与切形态扩服（DL-104）

传入 `--accept-image-drift` 后，会对漂移服务按摘要重钉：逐个解析远端 `<repo>@sha256:<digest>`，经私有 `candidate-compose-<tx_id>.yml` 拉取，并把拉取到的镜像 ID 打为项目专有标签 `mega2-active/<project>/<service>:current`。只有重钉服务的 `manifest.pinned_images` 与 `$AUTHORITY_ROOT/pinned-images-override.yml` 被更新；整个重钉过程绝不修改共享浮动 `:latest` 引用。

已钉部署切换配置形态时（例如 `storage-only -> megaui` 扩出 `megaui-next`、`website-db-init`、`views`），新增服务在 `pinned_images` 中没有键。未传 `--accept-image-drift` 时，入口会在任何拉取或容器变更之前以 `UNPINNED_SERVICE_DRIFT` 失败关闭，并提示 `--accept-image-drift`。传入 `--accept-image-drift` 后仅对新增或漂移服务按 `@sha256` 解析、摘要先拉、打 `:current` 标签并登记进 `manifest.pinned_images`；已钉服务保持原镜像 ID 与标签不变。

若本地 `mega2-active/<project>/<service>:current` 标签指向的镜像 ID 与 `pinned_image_id` 不符，且未传入 `--accept-image-drift`，则以 `IMAGE_DRIFT_BLOCKED` 拒绝。同 daemon 下项目 B 刷新共享 `:latest` 时，已钉项目 A 仍以自身 `:current` 镜像 ID 与 `--pull never` 运行与规划，全程不检查、不重打也不拉取 `:latest`。

钉定与旁路契约仅适用于 `deploy-local.sh` 构造的全部命令行调用。脱离 `deploy-local.sh` 裸跑且未加载 `-f $AUTHORITY_ROOT/pinned-images-override.yml` 的原始 `docker compose up` 不在该契约范围内：由安装器负责生成并挂载钉定覆写，同时把 CLI 参数下调为 `--pull never`。

`--pull never` 下调已用真实非 stub Docker Compose 实证：对声明 `pull_policy: always` 的服务执行 `docker compose up --no-start --pull never` 时不发生任何拉取即完成容器创建；同卡对照组以 `docker compose up --no-start --pull always` 对同一份 Compose 尝试拉取不可达的 registry 引用并失败。
### 部署后只读测试矩阵（DL-16）

`scripts/deploy_local/py/test_runner.py` 执行只读白名单。默认模式是 `read-only`。矩阵来自 `config_loader` 与 `deploy-state.json` 的有效配置。功能开关的字符串 `false` 保持关闭。Linux 上，除非显式设置了 `ports.mega2_http`，核心探测使用 `http://127.0.0.1:8000`。macOS 上发布的核心端口是 `9000`。

公开命令 `./deploy-local.sh test` 仍由 `scripts/deploy_local/py/app.py` 与 `scripts/deploy_local/sh_00_base.sh` 解析。这两个文件不在本卡写集内并保持不变，因此公开 CLI 仍拒绝 `test --mode=read-only`。写集内入口是 `scripts/deploy_local/sh_40_ops.sh` 的 `dl_test_cli`，由它运行 `test_runner.py`。

本套件使用的已注册只读路由：

| 探测 | 来源 |
|---|---|
| 健康 | `GET /api/v1/status` 返回 JSON 字符串 `http ready` |
| OpenAPI | `GET /api/openapi.json` |
| Git | 一次 `GET /{project}/info/refs?service=git-upload-pack`，并带 `Git-Protocol: version=2` |
| Traces | 仅当 `traces.enabled` 为真且带有授权令牌时请求 `GET /api/v1/traces/capabilities` |

Mega2 没有注册 `GET /api/v1/health`、`GET /api/v1/repos`、`GET /api/v1/users`、`GET /api/v1/refs` 或 `GET /api/v1/tombstones`。仓库、用户、ref 与 tombstone 的增长，从 `git_repo`、`access_token` 与 `ssh_keys` 上的用户名、`mega_refs`、`mega_ref_tombstones` 的完整快照测量。快照在第一次探测之前采集，并在最后一次探测之后再采集。缺页、游标不前进或不完整列表会使本次运行失败。`GET`、`HEAD`、`OPTIONS` 以外的方法在发出请求前被拒绝。重定向被拒绝。

未启用的模块打印 `SKIP(reason)`。本卡不执行后续的作用域过滤、部署钩子或外部 TLS 组。
### 按测试作用域过滤的跑后快照（DL-127）

跑后对比只保留 `dltest-` 测试作用域内的行。当该前缀出现在行身份或某个字符串字段中时，该行属于作用域，包括名为 `refs/heads/dltest-…` 的 ref。运行期间新出现的作用域外行计入 `ignored`，不会使本次运行失败。作用域内的行新增或消失会使运行失败。忽略计数以 `# ignored N foreign row(s)` 写入人类可读汇总，同时也写入 JSON 汇总，失败时同样保留。

快照覆盖 `mega_refs`、`mega_ref_tombstones`、用户身份和 `git_repo`。探测开始前采集一次，结束后再采集一次。每一页都会读取。缺少 `items` 列表时失败关闭。跨页移动的作用域外行不会被报成作用域内增长。

### 默认部署后只读钩子（DL-56）

成功的向导部署只有在健康检查、可选的账号配置、SSH 检查和网关启动之后才会进入 `print_install_summary`。写集内适配器 `scripts/deploy_local/sh_40_ops.sh` 在该处运行 `test --mode=read-only`。矩阵失败时只返回非零退出码。钩子不会停止容器、重启服务或删除数据卷。

`MEGA2_POST_DEPLOY_TEST=off` 与 `SKIP_POST_TEST=1` 会跳过探测。已 source 的适配器也接受 `--skip-post-test`。跳过的运行会写入已有的权威清单。公开命令 `./deploy-local.sh --skip-post-test` 与 `./deploy-local.sh test --post-deploy` 仍由未改动的 `app.py` 和 `sh_00_base.sh` 解析；这两个文件不在本卡写集内，这些命令在那里被拒绝。

每条用例结果写成 NDJSON v1 记录，含 `schema_version` 1 和 `event` `test.result`，运行以 `test.summary` 结束。这里不调用部署用的 `EventBus` 构造函数：`events.py` 不在本卡写集内，而该构造函数依赖本树未提供的密钥脱敏器。汇总通过 `sync_manifest_durable` 写入已有的 `$AUTHORITY_ROOT/deployment-manifest.json`。钩子不会创建清单。清单缺失时写回失败。读改写持有排他锁，核对部署身份，并把替换失败与 `.manifest-sync-pending` 上的 `MANIFEST_DIR_SYNC_PENDING` 分开。`--post-deploy --dry-run` 在任何探测或写入之前被拒绝。矩阵来自有效部署设置。

### 外部 TLS 网关只读组（DL-30）

当 `access=external` 时，只读矩阵增加 TLS 边界组。连接主机、Web 端口、对象端口、SNI、Host 头和 CA 路径来自计划或有效部署状态。Web 检查使用 `ports.gateway_web` 和 `/api/health`。MegaUI 对 `/` 返回 `302`；信任行只要求握手已验证，`/` 可以返回 `200` 或 `302`。对象健康检查使用 `ports.gateway_object`。`storage-only` 模式只把 Web vhost 行标为 `SKIP(storage-only-no-web)`。

没有 `ca_file` 时，系统信任根必须完成握手。有 `ca_file` 时，所给 CA 必须完成握手。当所给 CA 是私有 CA 时，系统信任根必须以 `certificate-verify-failed` 拒绝。公信 `ca_file` 仍可能被系统信任根接受。连接错误或其他 TLS 错误不算拒绝。客户端要求对端证书，检查 SAN，并且不回退到通用名。未列入的主机名必须以主机名不匹配失败，而不能把无关的证书链错误算作该项。已验证会话上的错误 `Host` 必须返回 `421`。`megaui` 模式下 Web 端口的 `/api/internal` 必须返回 `404`。TLS 监听口上的明文必须返回 `400`。Nginx 把状态 `497` 映射为 `400`。

客户端记录自己发出的 `Host` 头，并包含端口。该值不是上游证据。当连接器报告 `upstream_host` 时，它必须等于发出的头。否则必须从 Compose 挂载的 `/etc/nginx/conf.d/default.conf` 或 `targets.gateway_config` 解析当前网关 `default.conf`，并确认对象 server 的 `/_mega_gateway_health` 传递了 `Host $http_host`。只出现在 Web server 中的 Host 行不算数。两种观察同时存在时必须一致。当连接器报告 `upstream_plaintext_count` 时，计数必须为 0。缺少计数表示证据不可用，而不是已验证的零。在线客户端看不到上游计数。

`dl_external_probe` 只有在 source `scripts/deploy_local/sh_40_ops.sh` 或打包后的安装器之后才能调用。它接受连接主机、端口、可选 CA 文件、`--sni`、`--host-header`、`--web-port`、`--object-port`、`--mode megaui|storage-only` 和 `--gateway-config`。`--mode storage-only` 只探测对象监听口。探测失败返回非零。非数字端口返回 `EXTERNAL_PORT_INVALID`。`./deploy-local.sh test --external-probe` 仍被未改动的公开分发器拒绝。本树签发的自动 CA 叶子证书包含 `authorityKeyIdentifier`。更早签发且缺少该扩展的叶子证书无法通过严格校验，必须重新签发。客户端校验不会放宽。

### 可逆写入矩阵（DL-17）

写集内适配器 `dl_test_reversible` 运行 `test --mode=reversible-write`。公开命令 `./deploy-local.sh test --mode=reversible-write` 在 DL-128 之前保持关闭，错误码为 `REVERSIBLE_WRITE_NOT_YET_ENABLED`，退出码为 78。额外的公开参数，包括 `--dry-run` 和 `--json`，由未改动的 `app.py` 解析器更早拒绝，错误码为 `UNKNOWN_ARGUMENT`，退出码为 2。形状矩阵由 `dl_test_reversible --dry-run --json` 打印，且不发送请求。部署后钩子从不选择该模式。

认证按路由区分。标签、Webhook 和 OCI 上传发送 `Authorization: Bearer`。访问令牌的生成、列表和删除使用 Mega2 `LoginUser` 的 cookie 会话，即 `auth.cookie`。单独的 Bearer 令牌不能认证令牌路由。SSH 与 GPG 也使用该 cookie 会话，并延后到 DL-128。缺少 Bearer 凭据时为 `SKIP(auth-required)`。令牌行缺少 cookie 时为 `SKIP(session-required)`。字符串 `false` 使功能保持关闭。非字符串凭据视为不存在。

| 形态 | 认证 | 资源 | 决定 |
|---|---|---|---|
| `megaui` | Bearer | 标签 | 运行 |
| `megaui` | 无 | 标签 | `SKIP(auth-required)` |
| `megaui` | cookie | 访问令牌 | 运行 |
| `megaui` | 仅 Bearer | 访问令牌 | `SKIP(session-required)` |
| `megaui` | Bearer | Webhook | 运行 |
| `megaui` | Bearer | OCI 上传 | `oci` 启用时运行，否则 `SKIP(oci-disabled)` |
| `megaui` | 任意 | SSH 密钥 | `SKIP(ssh-disabled)` 或 `SKIP(deferred-dl-128)` |
| `megaui` | 任意 | GPG 密钥 | `SKIP(gpg-disabled)` 或 `SKIP(deferred-dl-128)` |
| `storage-only` | Bearer | Webhook | `SKIP(storage-only-no-webhook)` |
| `storage-only` | cookie | 访问令牌 | 仅当 OCI、用户令牌和 `website_api_base_url` 都具备时运行，否则 `SKIP(storage-only-no-user-tokens)` |
| `storage-only` | 任意 | SSH 密钥 | `SKIP(ssh-disabled)` 或 `SKIP(storage-only-no-ssh)` |
| `storage-only` | 任意 | GPG 密钥 | `SKIP(gpg-disabled)` 或 `SKIP(storage-only-no-gpg)` |

| 资源 | 创建 | 删除 | 定位符 | 删除状态 | 认证 |
|---|---|---|---|---|---|
| 标签 | `POST /api/v1/tags` | `DELETE /api/v1/tags/{name}` | 标签名 | 200 | Bearer |
| 访问令牌 | `POST /api/v1/user/token/generate` | `DELETE /api/v1/user/token/{key_id}` | 掩码列表中的数值 id | 200 | cookie |
| SSH 密钥 | `POST /api/v1/user/ssh` | `DELETE /api/v1/user/ssh/{key_id}` | 数值 id | 200 | cookie，延后 |
| GPG 密钥 | `POST /api/v1/gpg/add` | `DELETE /api/v1/gpg/remove` | `key_id` | 200 | cookie，延后 |
| Webhook | `POST /api/v1/webhooks`，`active: false` 且没有 `name` | `DELETE /api/v1/webhooks/{id}` | 数值 id | 200 | Bearer |
| OCI 上传 | `POST /v2/{repo}/blobs/uploads/` | `DELETE /v2/{repo}/blobs/uploads/{uuid}` | UUID | 204 | Bearer |

意图行写入项目目录（`targets.intent_root` 或 `state_dir`）中的 `test-intents.ndjson`。目录模式为 `0700`，文件模式为 `0600`。每个资产带有唯一的 `dltest-` 标记。该行在创建请求发出之前 fsync。重复资产会被拒绝。日志不是进程工作目录。失败的追加会截断回先前长度。硬中断之后，下次运行前把日志截断到最后一个完整换行。失败的 `CommonResult`（`req_result` 不为 true），或回显了不同名称的标签创建，都不能授权删除。令牌 id 从成功的 `GET /api/v1/user/token/list` 信封解析，使用 Mega2 的掩码形式（令牌为 ASCII 且不少于 32 字符时为 `plaintext[:7] + "-******-" + plaintext[32:]`）。常量 `******`、未包装的列表以及多于一行的匹配都会被拒绝。明文不会出现在控制台文本中。

### 独立缺失探针、三态报告与信号清理（DL-57）

已删除测试资产的缺失由独立读取器证明，而不是由执行删除的同一响应证明。`--keep-test-data` 留存标记和任何零残留宣告仍由 DL-128 负责。本卡不开放可逆写入 CLI 入口。公开命令 `./deploy-local.sh test --mode=reversible-write` 仍以 `REVERSIBLE_WRITE_NOT_YET_ENABLED` 关闭。

`independent_probe` 只为已核实的 SQL 表构造受控只读 `SELECT count(*)`。`gpg_key.rs` 提供定位和过滤字段 `user_id`（文本）、`key_id` 与 `fingerprint`。`oci_upload.rs` 提供 `uuid` 与 `repo_name`。标签、令牌、SSH 和 Webhook 的缺失通过分页列表按精确定位符检查：标签 `name`、令牌和 Webhook 的数值 `id`、SSH 的 `finger`。观察到的数据库身份只来自 `reader.identity()`，包含库名、实例 id 和主机。调用方传入的身份不能覆盖该连接。期望身份必须独立确立，读取器不会与自身比较。缺少只读凭据、探针查询失败、错库、同库名异实例以及同名异宿主，一律降为 `UNVERIFIED_MANUAL_CHECK`。删前可见性检查与删后探针使用同一目标、过滤条件和已记录实例；删前可见性要求计数至少为 1。OCI 上传探针同时绑定 `uuid` 与 `repo_name`。删前未在该实例上看到的行不会被报告为 `VERIFIED_ABSENT`。

列表核验受 `MAX_PROBE_PAGES = 100` 限制，并在游标处终止。标签列表发送 `path=/`。令牌、SSH、Webhook 和标签分页接受 `page`/`per_page`、`next` 游标和整数 `total`。重复游标、非 2xx 页、失败的 `req_result`、畸形定位符类型、满页缺少或非整数 `total`，以及解码错误都会被拒绝。后续页上仍存活的资产视为残留并使本次运行失败。残留是单独的失败诊断，不是第四种公开报告状态。

结构化清理报告只使用三种公开状态：`VERIFIED_ABSENT`、`SKIP` 和 `UNVERIFIED_MANUAL_CHECK`。每个可操作结果贡献一行可归属记录。夹具探针不进入该统计。计数由这些行导出。缺少读取器或人工核查状态不会被报告为通过。未完成的运行以非零退出。

遇到 `SIGINT` 或 `SIGTERM` 时，即使未设置 `DL_TEST_INTENT_ROOT`，`dl_test_reversible` 也会启用 `dl_test_arm_cleanup`，并使用解析后的项目状态目录。陷阱调用 `dl_ops_cleanup_pending`，由它运行写集内 runner 的 `--signal-cleanup`，并带上 `--state-dir`；若已设置，还带上 `--config` / `DL_TEST_CONFIG`。清理重新读取 `0700` 意图目录和常规私有日志，拒绝符号链接或非 `0700` 目录，并且只处理项目与定位符都匹配已记录意图的 `dltest-` 资产。创建后会追加已解析定位符，后续行在锁内折叠，正常删除成功后会退役该意图。生产路径会取得真实的契约删除器。重放会推迟到日志锁释放之后，重复信号不会启动第二个工作者。HTTP `404` 只按状态码接受，不按异常文本，也不按资产名中的 `404` 子串。`500` 会使该资产保持未解决。如果没有删除器，命令失败关闭并把资产报告为未解决。确认完成后追加 `{"asset": ..., "done": true}`，因此第二次运行不会重复删除。陷阱仍会衔接 `cleanup_tmp`。

### 未证明归属卷与残留围栏守卫（DL-58）

当首认意图仍处于 `phase: claiming`（`.claim-intent.json` 存在）且 `mega2-auth-${project_name}` 卷存在但缺少 `com.mega2.authority_schema` 标签时，无论是 `Prefix 0d`（匹配的 `mega2-auth-${project_name}` 容器仍挂载该无标签卷）还是 `Prefix 0e`（容器已被 prune，只剩孤立无标签卷），均以 `AUTHORITY_UNPROVEN_VOLUME` 失败关闭。`deploy-local.sh` 在这两种情况下绝不自动执行 `docker volume rm`，并完整保留卷内容；请只读核对卷内无他主数据后由运维手动删除，或改用不同的 `-p` 项目名避让。

所有写入与运维入口在获锁后先执行残留围栏守卫。遗留的 `*-fence-state.json`（`backup-fence-state.json`、`update-fence-state.json`、`restore-fence-state.json`、`pre_freeze_state.json`）、孤立的 `$AUTHORITY_ROOT/rollback-compose-*.yml` 或 `candidate-compose-*.yml` 文件，以及孤立的 `mega2-rollback/<project>/*` 或 `mega2-candidate/<project>/*` 镜像标签，一律报 `RESIDUAL_FENCE_STATE` 并零写盘退出。只有对应入口才可合规重入自身围栏态（例如 `update` 对应 `update-fence-state.json`，`migrate*` 对应 `pre_freeze_state.json`）。崩溃重入按持久化的 11 字段快照恢复 `restart_policy`、`max_retry_count`、`was_running` 等原始值，绝不把中断运行留下的 `restart=no` 屏障误当作原策略。

### status、authority repair 与 authority unlock（DL-58）

`deploy-local.sh status`（亦即 `manifest status`）在不写盘的前提下实时比对现行容器与 `deployment-manifest.json`。对每个已钉服务输出精确分类：`in_sync`、`pinned_image_missing`、`current_tag_missing`、`current_tag_redirected`、`container_missing`、`image_id_drift` 或 `config_ref_drift`，并附已钉镜像 ID 与现行容器镜像 ID。

`deploy-local.sh authority repair` 会审计全部现存权威产物（清单、`.mega2-scope.json`、绑定归属标记、`.mega2-authority.json`、首认意图、`mega2-auth-*` 卷与容器标签）的 `(deployment_id, authority_root)` 是否一致。仅当全部产物零冲突一致时，才重建运行态 `mega2-auth-${project_name}` 容器及其带标签卷；任何冲突均报 `AUTHORITY_CONFLICT`，修复次数与写操作均为 0。

`deploy-local.sh authority unlock --lock-id <64 位十六进制 ID> --lock-token <64 位十六进制令牌>` 先核对精确容器 ID 与 `com.mega2.lock_token` 标签，再按 ID（绝不按名称）删除锁容器。若锁属于本机且 PID 仍存活（包括被 `SIGSTOP` 暂停的进程），以 `LOCK_HELD` 拒绝；令牌不符以 `LOCK_TOKEN_MISMATCH` 拒绝且不删除任何对象。

### 缺失探针与信号清理（DL-57）

`independent_probe` 为 `gpg_key`（`user_id`、`key_id`，见 `gpg_key.rs`）和 `oci_upload`（`uuid`、`repo_name`，见 `oci_upload.rs`）构造只读 `SELECT count(*)`。缺少凭据、查询失败、错库，以及同名但不同主机或实例，都标为 `UNVERIFIED_MANUAL_CHECK`。删除前没有看到的行不会被报成 `VERIFIED_ABSENT`。标签列表请求带 `path=/`。分页停在 `MAX_PROBE_PAGES`（100），并拒绝非 2xx。报告三态是 `VERIFIED_ABSENT`、`SKIP` 和 `UNVERIFIED_MANUAL_CHECK`。`SIGINT` 按 `0700` 意图日志重放。重放遇到 404 表示资产已经不存在。合成的信号用例使用私有日志，不会把运行中的意图标成完成。公开 CLI 的执行和零残留策略留在 DL-128。本卡没有生产 SQL 连接：没有注入只读 reader 时，SQL 证据保持人工核对。

### 可逆写入解锁、密钥删除与留存（DL-128）

公开的 `./deploy-local.sh test --mode=reversible-write` 仍以 `REVERSIBLE_WRITE_NOT_YET_ENABLED` 关闭。保留的 DL-57 分发器继续拥有该公开路由，`--dry-run` 同样关闭。执行入口是已 source 的适配器 `dl_test_reversible`，它设置 `DL_REVERSIBLE_ADAPTER=1` 并运行 runner。`dl_test_reversible --dry-run --json` 打印矩阵且不发送请求。部署后钩子从不选择该模式。

SSH 删除为本次运行生成新的 Ed25519 密钥，向 `POST /api/v1/user/ssh` 提交 `{title, ssh_key}`，在 `GET /api/v1/user/ssh/list` 上匹配服务端 `finger`，再执行 `DELETE /api/v1/user/ssh/{id}`。私钥随即丢弃。GPG 删除生成新的公钥，在 `POST /api/v1/gpg/add` 之前把 `key_id` 写入意图，从 `GET /api/v1/gpg/list` 读取 `key_id`，再以 `{"key_id": ...}` 调用 `DELETE /api/v1/gpg/remove`。不是按指纹或 `key_id` 解析的删除视为失败。缺少定位符记为 `unresolved`，不会崩溃。

`--keep-test-data` 只接受非 dry-run 的适配器运行。已创建资产保留，写入 `kept: true`，摘要记录 `KEEP_TEST_DATA_RETAINED` 且 `zero_residue_claim: false`。运行中的 `SIGINT` 或 `SIGTERM` 不删除留存资产。`dl_test_reversible_keep_data` 是留存入口。显式 `--signal-cleanup` 会删除留存资产。失败的删除保持待清理。第二次清理不再发出删除。

只读默认传输保持不变。urllib 传输只用于适配器的可逆写入，并返回原始响应字节。`run-context.json` 保存运行 id、项目、账户和目标，不保存 bearer token。文件以原子方式写入，模式 `0600`，并拒绝符号链接。运行、目标、项目或账户冲突会被拒绝。

SQL reader 使用 `database.name`、`database.instance_id`、`database.host` 和 `database.readonly_dsn`。期望身份是配置中的库名加上主机或实例。reader 观察 `current_database()` 和服务器地址，不能提供期望身份。`database.instance_id` 必须等于该观察地址；地址为空时等于库名。错库、同名不同主机、查询失败、缺少只读凭据，分别记为 `UNVERIFIED_MANUAL_CHECK`。夹具自检使用私有日志，不计入运行用例。

### 全量一次性隔离栈（DL-18）

公开的 `./deploy-local.sh test --mode=full-disposable` 仍返回 `UNKNOWN_SUBCOMMAND`。已 source 的适配器 `dl_test_disposable` 设置 `DL_DISPOSABLE_ADAPTER=1`。dry-run 只打印矩阵，不创建任何东西。非 dry-run 生成新的 `dltest-` 项目，`DL_DISPOSABLE_ROOT` 只作为父目录，并且只删除本次分配的私有子目录。`compose up` 在进程启动前就记为已尝试，因此启动失败或中断仍会执行 `compose down -v`。down 成功之前保留 Compose 文件。清理不会重入。销毁之后再次读取生产文件和外部哨兵。清单包含 `.env` 的 `MEGA_DATABASE__EXTERNAL_PORT`、计划级 `database.external_mega2_url` 以及其他有效来源。渲染栈设置 `MEGA_DATABASE__DB_TYPE`、`MEGA_DATABASE__DB_URL`、`MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID`、`MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY`、`MEGA_REDIS__URL`，以及 mega2 的 `command: ["service", "http", "--host", "0.0.0.0", "-p", "8000"]`。`rustfs-init` 创建 `dltest` 桶。就绪等待 `/api/openapi.json` 或 `/api/v1/status`。`storage-only` 跳过评审用例。评审调用 `POST /api/v1/cl/list` 和 `GET /api/v1/push-queue/snapshot`。OCI 调用 `GET /v2/`。空白 schema 用例统计 public 表数量。schema 默认端口不算生产清单。`--config` 绑定 `config_dir`，从而读取 `.env` 和 `deploy-state.json`。残留检查针对 `dltest-` 项目的容器和卷。启动或拆除期间的信号会先完成 `compose down -v` 再退出。适配器把 `INT` 和 `TERM` 转发给 runner。生产 runner 拒绝 `DL_DISPOSABLE_COMPOSE_STUB`。

#### 加锁下载与 pull 归属（DL-12）

Compose 下载先取排他锁，写入本次运行的 `.part`，核对长度，确认字节落盘后才替换目标文件。进度事件使用 `compose.` 前缀并带上字节速率。没有 Content-Length 时 `total` 保持 null。首次部署读取平台 `@sha256` 摘要。旧版 Compose 没有 `--policy` 且策略为 missing 时，已在本地的镜像予以保留。一行缓存同时点名多个镜像，或没有点名，归属为 `unknown`。重试耗尽不会删除容器。无漂移的锁定镜像使用 `omit-pull`，并且不构造 pull 参数。 安装器入口为 `./deploy-local.sh download --url <url> --dest <path>` 与 `./deploy-local.sh download plan-pull --images <a,b> --policy <policy>`。

#### 锁定镜像启动时不执行显式 pull（DL-126）

下载进度、重试、`@sha256` 候选 Compose 委托拉取、没有 `--policy` 的旧 Compose 回退，以及锁定镜像的 `omit-pull` 仍然有效。当每个锁定镜像都匹配且没有漂移时，`up` 和启动追加 `--pull never`，并省略显式 pull。 安装器入口为 `./deploy-local.sh download plan-pull --images <a,b> --policy <policy> --pinned <file>`。

#### 部署观测矩阵（DL-13）

`up` 的输出以非阻塞方式排空。观测循环读取 `docker compose ps --all --format json`，同时接受 JSON 数组和 NDJSON，并按完整容器 ID 匹配。`website-db-init` 以退出码 0 结束时为 Completed。`rustfs-init` 的任何提前退出（包括退出码 0）都是失败；运行且健康为 Running/Healthy。尚未就绪的下游标记为 `Waiting for {dependency}`。排障把阻塞上游排在被阻塞的下游之前。全局超时会终止并回收全部子进程。不会删除卷。 安装器入口为 `./deploy-local.sh watch --timeout <seconds>`。

## 9. 部署权威清单与镜像钉定

#### 部署后只读测试矩阵（DL-16）

`./deploy-local.sh test` 默认进入 `--mode=read-only`。只读运行按有效配置推导白名单，只执行已部署模块对应的探针；未启用模块的用例输出结构化 `SKIP(<原因>)` 行，而非静默通过，该原因同时写入机器可读汇总。

所有探针经只读客户端发出：方法白名单仅含 `GET`、`HEAD`、`OPTIONS`，其它动词在到达实例之前本地即被拒绝，因此只读运行绝不会向真实实例发出 `DELETE`。

- `http.health`、`http.openapi`、`api.repos` 读取健康端点、OpenAPI 文档与有界仓库列表。
- `git.capabilities` 以 `Git-Protocol: version=2` 请求 `/project.git/info/refs?service=git-upload-pack`，仅得到纯 v2 能力通告；不请求 refs，也不发送 `ls-refs` 命令。
- `git.refs` 与 `git.tombstones` 在 Git 探针前后对比测试作用域内的 ref 与 tombstone 列表，二者均零新增行。
- `traces.capabilities` 仅在 Traces 已启用时调用受权的 `/api/v1/traces/capabilities`；否则输出 `SKIP(traces-disabled)`。
- `scope.user.delta` 在核心探针前后对测试作用域内用户取快照，证明用户零增量。

`./deploy-local.sh test --mode=read-only --dry-run --json` 仅输出白名单矩阵（每个用例的 decision、group、module、reason），不发任何请求，也不向实例写入。运行器适配函数位于 `scripts/deploy_local/sh_40_ops.sh`（`dl_test`、`dl_test_cli`、`dl_test_matrix`）。

#### 按测试作用域过滤的部署后快照对比（DL-127）

部署后对比绝不对整个实例做差异比较。`ScopeSnapshot` 抓取 `users`、`refs` 与 `tombstones` 列表，并把每一行分为归属行（其键以测试作用域前缀开头，默认 `dltest-`）与外部行。比较只在归属行之间进行；无法识别归属的行一律视为外部行。

只读运行期间出现的外部行——例如同一实例上来自其它仓库的并发推送——计入 ignored，绝不会导致运行失败，因此共享实例不会出现伪误报。测试作用域内的增长仍然判失败，并指明增长的资源名。ignored 计数写入运行汇总（`ignored`），运维人员可据此确认确实观察到并发活动，而不是被静默忽略。

`scope.snapshot` 用例围绕核心只读探针执行该对比；`scope.user.delta` 保留更窄的仅用户检查。

#### 部署后自动只读验证（DL-56）

`deploy` 健康检查通过后，安装器自动执行 `test --mode=read-only`。该钩子只运行只读矩阵，绝不会运行 reversible-write 或 full-disposable 模式。

矩阵失败仅产生非零退出码。钩子不会停止、重启、删除或重建容器，也不会删除或清理数据卷，因此只读验证失败时，已部署栈保持原样。

两个显式开关可关闭自动运行；任一开关生效时，后置验证完全不会执行：

- 命令行：`--skip-post-test`
- 环境变量：`MEGA2_POST_DEPLOY_TEST=off`

每条结构化只读结果同时发射到 NDJSON v1 事件总线（`{"v": 1, "stream": "deploy-local-test", "event": "test.result", ...}`，随后一条 `test.summary`），包含 `run_id`、用例、分组、状态与结构化原因；`--events <file>` 可将事件追加写入该文件。

汇总结果与跳过清单经 `sync_manifest_durable` 写回权威清单 `deployment-manifest.json`：先写入 `0600` 暂存文件并 fsync，记录同步意图标记，再替换清单并对父目录 fsync。父目录同步失败抛出 `MANIFEST_SYNC_PENDING` 并保留意图标记，下次 `sync_manifest_durable` 调用继续完成耐久落盘；文档中任何明文凭据在写入前即被拒绝。

#### 外部 TLS 网关只读测试组（DL-30）

当栈通过外置监听口对外发布（`access=external`）时，只读矩阵追加 TLS 边界测试组。探针接口接受显式目标主机，因此 `migrate import` Stage 2 之类的调用方可直接探测远端网关（`dl_external_probe <host> <port> [ca-file]` 或 `tls_gateway.dispatch(["--external-probe", <host>, <port>, <ca-file>])` → `tls_gateway.external_probe`）。

- 信任：无 `ca_file` 时系统信任根必须拒绝私有 CA；提供私有 `ca.crt` 时握手必须成功且 `/_mega_gateway_health` 返回 `200`。
- 严格 SAN：探测客户端要求对端证书并开启完整主机名校验，因此未列入证书 SAN 的主机名被拒绝。
- 错误 `Host`：在合法的 TLS+SNI 连接上发送与网关主机不符的 `Host` 头，Nginx 返回 `421`。
- Web 边界：`megaui` 模式下 `/api/internal` 必须返回 `404`；`storage-only` 模式下 Web vhost 用例不适用，输出结构化 `SKIP(storage-only-no-web)`。
- 对象网关：`/_mega_gateway_health` 返回 `200`，且反代请求保留配置的 `Host` 头。
- 明文：向 TLS 监听口发送明文 HTTP 必须得到 `400`（Nginx 在请求到达上游前即拒绝）。

`access=local` 时整组不适用，每个用例输出 `SKIP(access-local)`。

#### 可逆写入模式（DL-17）

`test --mode=reversible-write` 需显式开启，自动部署后钩子绝不会选择该模式。其白名单固定为经 Mega2 路由源码核实的 6 类资源。除 OCI 登记路径外，路由都挂在 `/api/v1` 下。JSON API 的成功响应使用 `CommonResult` 信封，载荷位于 `data`。

| 类别 | 创建 | 删除 | 定位字段 | 成功状态 |
|---|---|---|---|---|
| `tag` | `POST /api/v1/tags`（`name`，可选 `target`） | `DELETE /api/v1/tags/{name}` | 标签 `name` | 创建 `200`，删除 `200` |
| `access_token` | `POST /api/v1/user/token/generate`，正文 `{"expires_in_days": ...}`；明文位于 `CommonResult<String>.data` | 先 `GET /api/v1/user/token/list`，再 `DELETE /api/v1/user/token/{key_id}` | 数值 `id`，布尔值不算 | 创建 `200`，删除 `200` |
| `ssh_key` | `POST /api/v1/user/ssh`，正文 `{"title","ssh_key"}`，须为合法 Ed25519 公钥；服务端计算 `finger` | 先 `GET /api/v1/user/ssh/list`，再 `DELETE /api/v1/user/ssh/{key_id}`（`i64`） | 按服务端 `finger` 解析出的数值 `id` | 创建 `200`，删除 `200` |
| `gpg_key` | `POST /api/v1/gpg/add`，正文 `{"gpg_content"}` | 先 `GET /api/v1/gpg/list`，再 `DELETE /api/v1/gpg/remove`，正文 `{"key_id": ...}` | 从列表读取的 `key_id` | 创建 `200`，删除 `200` |
| `webhook` | `POST /api/v1/webhooks`，正文 `{"target_url","secret","event_types":["cl.created"] 或 ["*"],"active":false}`，不含 `name` | `DELETE /api/v1/webhooks/{id}`；`id` 位于 `CommonResult.data.id` | 数值 ID | 创建 `200`，删除 `200` |
| `oci_upload` | `POST /v2/{repo}/blobs/uploads/` | `DELETE /v2/{repo}/blobs/uploads/{uuid}` | UUID 取自 `Docker-Upload-UUID` 或 `Location`；响应体为空 | 创建 `202`，删除 `204` |

这 6 类之外的资源（trunk 推送、CL、OCI manifest 提交、Artifacts、Traces）在任何传输调用之前即被白名单拒绝。写入器把每次创建和删除都绑定到契约中的方法、路径、定位字段和状态码。

形态 × 认证 × 资源矩阵决定每一行：

| 资源 | `megaui` | `storage-only` | 认证 / 特性前提 | 本卡 |
|---|---|---|---|---|
| `tag` | 具备凭据时执行 | 执行；tag 路由仍然挂载 | 缺少认证 → `SKIP(auth-required)` | 创建并删除 |
| `access_token` | 具备凭据时执行 | 仅当 `merge_oci_user_tokens` 成立（启用 `oci`、接受用户 Token、已配置 website API base URL）时执行，否则 `SKIP(storage-only-no-user-tokens)` | 缺少认证 → `SKIP(auth-required)` | 创建、列表、删除 |
| `webhook` | 具备凭据时执行 | `SKIP(storage-only-no-webhook)`，因为未挂载 `webhook_router` | 缺少认证 → `SKIP(auth-required)` | 创建并删除 |
| `oci_upload` | 启用 `oci` 时执行 | 相同 | `SKIP(oci-disabled)` 或 `SKIP(auth-required)` | 创建并删除 |
| `ssh_key` | SSH 启用且具备凭据时执行 | `SKIP(storage-only-no-ssh)` 或 `SKIP(ssh-disabled)` | 缺少认证 → `SKIP(auth-required)` | 创建、列表，并按数值 ID 删除 |
| `gpg_key` | GPG 启用且具备凭据时执行 | `SKIP(storage-only-no-gpg)` 或 `SKIP(gpg-disabled)` | 缺少认证 → `SKIP(auth-required)` | 创建、列表，并按 `key_id` 删除 |

每次发起创建请求之前，套件向持久的 `0700` 项目目录（默认 `.deploy-local-test-intents`，绝不是退出时删除的临时目录）中的 `test-intents.ndjson` 追加一条含唯一 `dltest-` 资产标识和非空 UTC `at` 时间戳的意图记录。该文件必须是普通 `0600` 文件。套件拒绝符号链接、`0644` 日志和未终止的尾行，把校验与追加串行化，并在发送创建请求前同时 fsync 文件和父目录。删除失败时保留该意图证据。

临时凭证由渲染为 `<redacted>` 的句柄包装。运行器会对失败详情、流式输出、摘要 `detail` 字段和 `test.result` 事件脱敏，因此生成的 Token 永不以明文出现在控制台。

同时给出 `--dry-run` 与 `--post-deploy` 会在分发前被拒绝。dry-run 或跳过预览不会打开 `--events` 文件。DL-128 之后，公开 CLI 入口通过已配置的 HTTP 传输执行白名单矩阵。直接的进程内 `test_runner.main` 调用仍保持关闭，除非公开处理函数打开门控。`./deploy-local.sh test --mode=reversible-write --dry-run --json` 仍输出形态矩阵。

#### 独立缺失探针、三态报告与信号清理（DL-57）

删除后的缺失由独立读者证明，绝不使用执行删除的同一响应自证。`--keep-test-data` 留存与已开放的 CLI 门控见下方 DL-128 小节。

`independent_probe` 只对已核实的 SQL 表构造受控只读 `SELECT count(*)`：`gpg_key`（`src/callisto/gpg_key.rs:7-18`：文本 `user_id`、`key_id`、`fingerprint`）与 `oci_upload`（`src/callisto/oci_upload.rs:7-14`：`uuid`、`repo_name`）。SSH 表为 `ssh_keys`（`src/callisto/ssh_keys.rs:7`），列为 `finger` 与 `username`。Tag、Token、SSH 与 Webhook 的缺失通过分页列表核对，定位字段分别是 tag `name`、token 与 webhook 的数值 `id`、SSH `finger`。观察到的数据库身份只来自 `reader.identity()`。调用方传入的 `identity=` 不能覆盖该连接。身份缺失、为负、无效或互相矛盾时，一律降级为 `UNVERIFIED_MANUAL_CHECK`。删前可见性检查要求计数至少为 1，并与删后探针使用同一目标、同一过滤条件和同一已记录实例。OCI 上传探针同时绑定 `uuid` 与 `repo_name`。

列表核验受 `MAX_PROBE_PAGES = 100` 限制，按游标终止，重复游标以 `cursor did not advance` 拒绝，并拒收非 2xx 页面以及不是列表的 `items`。第 2 页及之后仍存活的资产记为 `RESIDUE_DETECTED`。

运行器摘要携带每个资产的真实状态 `VERIFIED_ABSENT`、`UNVERIFIED_MANUAL_CHECK` 与 `RESIDUE_DETECTED`，以及带原因的 `SKIP` 行。缺失 reader 或人工核对状态绝不会被报告为通过，报告计数由这些条目计算得出。

收到 `SIGINT` 或 `SIGTERM` 时，清理逻辑重读 `0700` 意图目录和普通私有日志，拒绝符号链接以及 `0755`/`0777` 目录，并且只处理 `dltest-` 资产。有传输可用时使用真实契约删除器。没有删除器时命令失败关闭，并把资产报告为未解决，不会宣称 `deleted: true`。确认完成后在日志锁下追加 `{"asset": ..., "done": true}`，因此第二个进程运行不会重复删除。`dl_test_arm_cleanup` 与现有 `cleanup_tmp` 的 INT/TERM 陷阱串联。

#### 可逆写入开放、密钥删除与留存（DL-128）

公开入口 `./deploy-local.sh test --mode=reversible-write` 已开放。分发经过 `LIFECYCLE_HANDLERS["REVERSIBLE_WRITE_NOT_YET_ENABLED"]`。未注入测试传输时，运行器根据生效的 `targets.core` URL 与 `auth.token` 构造 urllib 传输。

SSH 删除先把合法 Ed25519 公钥以 `{title, ssh_key}` 提交到 `POST /api/v1/user/ssh`，再在 `GET /api/v1/user/ssh/list` 上匹配服务端计算的 `finger`，最后执行 `DELETE /api/v1/user/ssh/{id}` 并要求 `200`。GPG 删除先把 `{gpg_content}` 提交到 `POST /api/v1/gpg/add`，从 `GET /api/v1/gpg/list` 读取 `key_id`，再发送 `DELETE /api/v1/gpg/remove`，正文为 `{"key_id": ...}`，并要求 `200`。未知路径和缺失定位字段都视为失败。

`--keep-test-data` 仅允许用于非 dry-run、非 post-deploy 的 `reversible-write`。其它组合返回 `UNKNOWN_ARGUMENT`。留存在删除之前生效：已创建的 `dltest-` 资产保留，并在持久 `0700` 项目意图日志中追加 `kept: true`。摘要记录 `KEEP_TEST_DATA_RETAINED`，绝不宣告零残留。`--signal-cleanup <intent-root>` 重读该日志并执行真实契约删除，第二次调用的重复删除次数为 0。

`UNVERIFIED_MANUAL_CHECK` 记为未完成，`RESIDUE_DETECTED` 记为失败。夹具自检不计入运行用例计数。Tag、Token、SSH 与 Webhook 的列表核验按 `MAX_PROBE_PAGES = 100` 分页，拒绝重复游标、非 2xx 页面以及不是列表的 `items`。

#### 空白隔离销毁栈（DL-18）

`test --mode=full-disposable` 是显式选择的第三档。它按安装器选项 Schema 默认值初始化空白 Schema 项目 `dltest-{run_id}`（`public` Schema、零种子行、数据库名 `dltest_<run_id>`），并启动真实 Compose 栈：`mega2` 使用 Schema 中的镜像引用，Postgres/RustFS/MegaUI 绑定不与生产冲突的临时宿主端口，凭据按次生成，卷与网络以本次 run id 命名。

构造器把生成的模型交给 `compose_gen.disposable_compose`，去掉生产外部连接键；`storage-only` 形态还会去掉 review 相关 Web 服务。生产清单来自生效配置：`.env`、`deploy-state.json`、`database.external_*_url`、公共 URL 以及 `production.*` 覆盖项。启动前按结构化宿主/端口/URL 比较；命中则以 `PRODUCTION_ENDPOINT_LEAK` 中止。无法解析的 URL 或冲突宿主端口分别以 `PRODUCTION_INVENTORY_UNRESOLVED` 与 `PRODUCTION_PORT_COLLISION` 中止。比较不使用十进制子串，因此端口 `80` 不会命中 run id `dltest-80000`，端口 `5432` 也不会命中映射 `15432:5432`。

dry-run 与实际执行使用同一份按形态裁剪的矩阵。`storage-only` 跳过 review 变更列表用例，`oci:false` 在两条路径上都跳过 OCI 用例。OCI 操作（含可逆写入的 `oci_upload`）在临时 `0700` `DOCKER_CONFIG` 目录中执行，退出时删除该目录。

`deploy-local.sh` 内嵌纯标准库驱动，会对受控 URL 做探测，URL 不可达则失败，因此脱离仓根的单文件副本仍可执行检查。`SIGINT` 与 `SIGTERM` 处理函数在分配资源之前安装。清理过程串行执行，运行有界的项目级 `compose down -v`，并保留清理错误。销毁后从磁盘重读生产文件与外置哨兵，必须保持不变。

```bash
./deploy-local.sh test --mode=full-disposable --dry-run --json
./deploy-local.sh test --mode=full-disposable --json
```

#### 一致备份的预检与围栏状态（DL-19）

`backup` 严格遵循 Canonical 顺序：**(1)** 获取双锁并执行残留围栏检查；
**(2)** 调用 `inspect_local_write_authority(manifest, "backup", read_only=True)`，
完成全部只读预检与前像采样；**(3)** 仅在所有检查通过后按需调用
`commit_local_write_authority_adoption`；**(4)** 持久化 `prepared` 围栏；
**(5)** 在停止任何服务前创建全部回滚标签与固定 `rollback-compose-<tx_id>.yml`
文件；**(6)** 然后才撤销外置 `CONNECT`、核实拒绝生效，并执行三字段停写屏障。
本卡交付 Canonical **(2)** 以及 **(4)** 的 prepared 围栏持久化。残留围栏拒行、
排他围栏发布、回滚标签、`rollback-compose-<tx_id>.yml` 与三字段停写屏障由
DL-129 交付。双锁、纳管提交与 `REVOKE CONNECT` 由 DL-73 交付。`cutover-frozen`、`migrated-out` 与
`REVOKED` 以 `AUTHORITY_STATE_BLOCKED` 拒行；`fenced`、`locked`、`revoked`
或 `disabled` 等未知状态属于损坏清单，以 `MANIFEST_CORRUPT` 拒行。

成功的 Canonical 预检必须提供 Docker 驱动，并完成含残留标签与双权威锚点的
全量只读权威检查。被阻断或损坏的清单仍可在任何 Docker 调用之前仅凭状态判定
拒行。prepared 发布会在权威根锁内再次核对该权威，若已检查的权威不再放行
`backup`，则拒绝写入围栏。

外置 PostgreSQL 预检核验 `CREATEROLE`、`pg_signal_backend`、逐目标库执行单机制
`REVOKE CONNECT ON DATABASE <managed_db>` 的权限，以及受管角色非共享。PostgreSQL 16+
上 `pg_signal_backend` 必须是有效的 `USAGE`（`INHERIT FALSE` 的成员关系不够）；15 及
更早版本接受 `MEMBER`，而仅持 `MEMBER` 的管理员必须先 `SET ROLE pg_signal_backend`
才能终止后端，踢除路径必须遵守这一点。所声称的维护库必须与执行这些检查的同一连接的
身份行一致；成员关系与会话证据在前像读取之后会再采样一次，采样中途出现的会话或授权
一律按漂移拒行。`REVOKE CONNECT` 要求管理员拥有每个受管数据库。非所有者持有的
`CONNECT` 授权选项不能撤销所有者授予 `PUBLIC` 或受管角色的权限，因此不算权限。
目标库 ACL 还会被直接核验：每个控制、导出与迁库角色都必须持有直接 `CONNECT`
授权，且不得有意外的非受管登录仍保留 `CONNECT`。非共享检查覆盖双向成员关系、
按授权决定的继承、无关数据库 ACL、受管角色对无关库 `pg_database.datdba` 的休眠
所有权（即使该库 ACL 被显式置空）、`pg_shdepend` 与无关数据库上的
`pg_stat_activity` 活跃会话。其他数据库上的超级用户会话会被排除，除非该登录本身
就是受管角色，因为 `pg_has_role(..., 'USAGE')` 对每个超级用户都为真。PostgreSQL 16+
的继承由 `pg_auth_members.inherit_option` 决定，并以 `pg_has_role(..., 'USAGE')`
观察，而不是角色级 `rolinherit`：
`GRANT <managed> TO admin WITH ADMIN TRUE, INHERIT FALSE` 才是有效的非共享管理边，
即使管理员角色自身属性是 `INHERIT`；该授权上的 `INHERIT TRUE` 即使角色是 `NOINHERIT`
也仍算共享。每个受管角色都必须有这样一条边，且控制身份必须与受管角色不相交。
内置与外置 PG 必须显式区分；外置 `prepared` 围栏要求 `lock_phase="unmodified"`、
非空 `apply_order`、已持久化的受管角色范围，以及完整 Canonical 前像：

- `orig_managed_db_acl` 与等价映射 `orig_datacl`：原始 `datacl`，可为 NULL
- `orig_managed_db_settings` 与等价映射 `orig_db_settings`：每行保留
  `setdatabase`，避免把集群级设置和库级覆盖混为一谈
- `orig_schema_table_acl`
- `orig_role_privs`
- `orig_db_gucs`
- `orig_connlimit`
- `orig_default_acl`
- `orig_role_memberships`
- `orig_role_connlimits`

模式与表 ACL 通过显式的按库连接读取，而不是指望 `current_database()` 碰巧等于
某个参数。角色范围映射必须恰好覆盖已持久化的受管角色与控制身份。证据缺失或
格式错误均拒绝进入准备态；所有目录访问保持只读。

`$AUTHORITY_ROOT/backup-fence-state.json` 通过唯一排他暂存、文件与父目录 `fsync`、
待同步对账机制原子发布为 `0700` 目录内的 `0600` 文件。正常恢复读取在
`.manifest-sync-pending` 或围栏 sync-pending 标记仍存在时拒绝该文件，并拒绝模式
不是私有 `0600` 的普通文件。`os.replace` 之前创建的同步标记若本次发布失败会被
删除，因此重试不会被卡住。每个存在或不存在的服务都具有规范 11 字段元组
`(service, existed, cid, image_ref, image_id, repo_digests, rollback_tag,
rendered_compose_sha256, was_running, restart_policy, max_retry_count)`。`service`
是 `com.docker.compose.service` 标签，而不是容器名（`mega2-mega2-1`、`mega2-rustfs`）。
缺少该标签或缺少镜像摘要一律拒收。不存在的服务不会被编造 `rollback_tag`。`tx_id`
必须是文件名安全的记号。不完整的容器 inspect 存根一律拒收。

prepared 围栏耐久落盘之后，Canonical **(5)** 才给每个现存镜像打上不可变
`rollback_tag`，并写入 `$AUTHORITY_ROOT/rollback-compose-<tx_id>.yml`
（`image: <rollback_tag>`、`pull_policy: never`）。只有这些回滚资产存在之后，
Canonical **(6)** 才撤销外置 `CONNECT`、核实拒绝生效，再执行三字段停写屏障：
依次为 `docker update --restart=no`、`stop`、`inspect`，且 inspect 必须证明
`running=false`、`restart_policy=no` 与停止态 `status`。通过该屏障之后，才进行
限定作用域的会话终止与写入检查，然后才可继续隔离导出。这些后续步骤写在这里是为了
保持 Canonical 顺序完整；本卡并不执行它们。

本卡两个 CLI 入口均保持关闭：`backup` 以 `BACKUP_NOT_YET_ENABLED`、`backup verify`
以 `BACKUP_VERIFY_NOT_YET_ENABLED` 拒行。

#### 排他围栏发布、停前回滚钉扎与记录 CID 屏障（DL-129）

**残留检测与排他发布。** `refuse_residual_backup_artifacts()` 拒绝遗留的 `*-fence-state.json`、`candidate-compose-*.yml`、`rollback-compose-*.yml`（含悬空符号链接），以及本项目 `mega2-rollback/<project>/*` 孤立标签；其他项目的标签不阻断。标签枚举按生产驱动约定调用 `docker.run("image", "ls", ...)`。任何枚举失败，包括 unsupported 响应，都以 `RESIDUAL_FENCE_STATE` 拒行。`prepare_backup_fence()` 在 `$AUTHORITY_ROOT/.lock` 下先扫描残留并复核写权，再经 `publish_exclusive()` 发布 `backup-fence-state.json`：唯一 `0600` 临时文件先 `fsync`，写入 sync-pending 标记，再以 `os.link` 就位。目标已存在或为符号链接时报 `RESIDUAL_FENCE_STATE`，即使它在检查与 link 之间出现也绝不覆盖。若 link 之后父目录同步失败，围栏与标记都保留，并报 `FENCE_STATE_SYNC_PENDING`；正常读取在对账完成前拒绝该围栏。目标尚不存在但标记仍在时，新的发布同样拒行。

**SQL 与停服之前的回滚钉扎。** `prepare_pre_stop()` 先要求同一事务的耐久围栏已经落盘。随后在创建任何标签之前检查全部现存服务：记录的 `rollback_tag` 必须恰为 `mega2-rollback/<project>/<service>:<tx_id>`，活容器的 `Id` 与 `Image` 必须等于记录的 cid 与 `image_id`。只有 `no such image` 能证明计划标签不存在。泛化的 `not found` 或 `docker context not found` 报 `ROLLBACK_IMAGE_LOOKUP_FAILED`，绝不改派标签。标签已指向其他镜像时报 `ROLLBACK_TAG_OCCUPIED`。标签已经指向记录的镜像 id 时接受该标签，因此同一事务可以续跑。若后续 `docker tag` 失败，本次调用新建的标签会被撤掉。全部现存镜像钉扎完成后才写固定的 `rollback-compose-<tx_id>.yml`（`pull_policy: never`）。该文件必须是私有 `0600` 普通文件；符号链接或 CRLF 字节报 `FENCE_COMPOSE_DRIFT`。这些步骤先于任何 `REVOKE CONNECT` 或重启策略变更。`REVOKE CONNECT` 本身仍由 DL-73 交付。

**带读守卫的屏障。** `close_stop_barrier()` 始终通过 `read_fence_state` 重读围栏，并要求提供权威根。目标集合取自围栏中 `existed == true` 的服务，部分或空的名称列表一律拒行。任何 `update` 或 `stop` 之前，每个回滚标签都必须已经指向记录的镜像 id，且固定 Compose 字节必须一致。随后按记录的容器 id 复核活镜像，逐 cid 执行 `update --restart=no`、`stop`、`inspect`，最后再统一 inspect 复核。每一次 inspect，包括最终复核，都必须返回记录的 id。每个现存服务都必须满足 `running=false`、`restart_policy=no`、`status=exited`；id 不匹配报 `BACKUP_BARRIER_ID_MISMATCH`，字段未锁闭报 `BACKUP_BARRIER_OPEN`。完整外置 PG 前像仍是 DL-19 字段集：`orig_managed_db_acl`、`orig_managed_db_settings`、`orig_datacl`、`orig_schema_table_acl`、`orig_role_privs`、`orig_db_gucs`、`orig_connlimit`、`orig_default_acl`、`orig_role_memberships`、`orig_db_settings`、`orig_role_connlimits`，目标 `CONNECT` 与无关库证据保持不变。两个 CLI 门控继续关闭：`backup` 仍为 `BACKUP_NOT_YET_ENABLED`。

#### 可逆写入解禁、留存开关与按指纹删除（DL-128）

独立缺失探针就绪后，`test --mode=reversible-write` 不再被拒行：CLI 入口执行白名单矩阵，而部署后钩子仍然绝不选择该模式。

- `--keep-test-data` 有意保留已创建的资产。此类运行绝不宣告零残留通过：判定变为 `KEEP_TEST_DATA_RETAINED`，`zero_residue_claim: false`，命令以非零退出，避免把留存运行误认为干净运行。
- SSH Key 按公钥指纹删除（`DELETE /api/v1/users/me/ssh-keys/{fingerprint}`），绝不使用数值 ID。
- GPG Key 按 `key_id` 删除（`DELETE /api/v1/users/me/gpg-keys/{key_id}`）。
- 删除状态契约保持钉定：`DELETE` 未返回预期状态即判失败，不做重试。

#### 停前固定回滚文件与三字段屏障（DL-129）

Canonical 顺序仍是 `(1)-(5)`。步骤 `(1)` 获取项目锁，并以 `RESIDUAL_FENCE_STATE`
拒绝残留的 `backup-fence-state.json`（含悬空符号链接）、孤儿
`rollback-compose-*.yml` 或孤儿 `mega2-rollback/<project>/*` 标签，且零写入。
被阻断的权威状态仍在任何 Docker 或 PostgreSQL 调用之前拒行。步骤 `(2)` 仍是只读
预检：`CREATEROLE`、`pg_signal_backend`、逐库 `REVOKE CONNECT` 权限、非共享角色，
以及完整外置 PG 前像 `orig_managed_db_acl`、`orig_managed_db_settings`、
`orig_role_connlimits` 与 `orig_schema_table_acl`，并要求
`lock_phase="unmodified"` 和非空 `apply_order`。内置 PG 保持显式拓扑，不采样外置
目录。步骤 `(3)` 是接管，且只在这些检查通过之后进行。

步骤 `(4)` 只发布一次持久 `prepared` 围栏。发布使用唯一排他暂存、持续写到全部字节
落盘、`fsync` 与 `os.link`。`write_fence_state` 走同一排他路径，并且只接受 `0600`。
已被占用的路径（包括竞态中的胜者）以 `RESIDUAL_FENCE_STATE` 拒行，胜者字节保持不变。
每个存在或不存在的服务都保留规范 11 字段元组 `(service, existed, cid, image_ref,
image_id, repo_digests, rollback_tag, rendered_compose_sha256, was_running,
restart_policy, max_retry_count)`。`service` 是 `com.docker.compose.service` 标签，
而不是容器名。`absent_services` 必须与这些快照一致。后续重写绑定当前 `tx_id`，并拒绝
替换已存储的前像。发布后的父目录同步失败会保留可见围栏与待同步标记，供
`complete_pending_fence_sync` 对账。

步骤 `(5)` 只在该准备围栏落盘之后运行，并且检查、打标、组合文件发布与重写都在项目
准备锁下完成。每个存在的容器都按记录的 `cid` 做 inspect。实时状态为 `created` 或
`dead` 时，在任何打标之前以 `BACKUP_CONTAINER_NOT_STOPPABLE` 拒行。随后给每个现存
镜像打上 `mega2-rollback/<project>/<service>:<tx_id>`。已被占用的回滚标签不会被改挂。
Docker 调用使用 `run(*argv)`，与仓库客户端一致。固定的
`rollback-compose-<tx_id>.yml` 只发布一次（`0600`），并以 Compose 服务名为键。文件
把 `image` 设为回滚标签，并把 `pull_policy` 设为 `never`。第二次写入以
`ROLLBACK_COMPOSE_DRIFT` 拒行。标签映射与组合文件名写入持久围栏。打标失败只移除本
次尝试创建的标签，并且不停任何容器。替换前的重写失败会留下先前的准备记录。增强围栏
已经可见之后的父目录同步失败，会保留该围栏所点名的标签与组合文件。并发落败的准备
不会删除胜者的产物。

停服窗口按记录的 `cid` 操作每个容器：`docker update --restart=no`、`docker stop`、
`docker inspect`。屏障先要求持久围栏、由已校验快照导出的精确服务覆盖、每个回滚标签
解析到记录的 `image_id`，以及内容与准备围栏一致的普通非空组合文件。产物缺失或漂移
以 `ROLLBACK_NOT_FIXED` 拒行，并且不做任何变更。inspect 必须恰好返回一个容器，其
`Id` 等于记录的容器 ID，且字段显式非空：`State.Running` 为布尔值，`State.Status`
为字符串，`HostConfig.RestartPolicy.Name` 为字符串。歧义的 inspect 输出在任何
update 或 stop 之前就被拒绝。全部记录容器停止之后，最终再 inspect 一遍，要求它们
仍同时满足 `running=false`、`restart_policy=no` 与 `status=exited`。任一字段未闭合
即以 `BACKUP_BARRIER_OPEN` 拒行。替换上来的容器不会被 update 或 stop。

本卡 `backup` CLI 入口保持关闭（`BACKUP_NOT_YET_ENABLED`，退出码 78）。
`backup verify` 保持 `BACKUP_VERIFY_NOT_YET_ENABLED`。

#### 外置 PostgreSQL 排空与原地重建（DL-73）

锁按 `apply_order` 对每个受管库发一条语句：
`REVOKE CONNECT ON DATABASE "<db>" FROM PUBLIC, "<managed_role>"...`。
它覆盖 `PUBLIC` 和全部受管业务登录角色。控制和维护角色不在该列表中。
标识符使用双引号。含控制字符、双引号或反斜杠的名字，或仅大小写不同的两个名字，
在任何 `REVOKE` 之前以 `UNSAFE_IDENTIFIER` 拒行。带引号的 aclitem 角色会先去引号再匹配；
原先带 `WITH GRANT OPTION` 的 `CONNECT` 会连同该选项一起归还。

前像是 DL-19 的 `external_pg_lock_state`：`apply_order`、`orig_managed_db_acl`、
`orig_managed_db_settings`、`orig_role_connlimits` 与 `orig_schema_table_acl`，
再加上 `roles` 和 `maintenance_db`。调用方可以在第一次 `REVOKE` 之前把该前像落盘。
缺字段、缺少 `datacl`，或 `datacl` 不是 null 也不是非空字符串列表，都是
`EXTERNAL_PG_LOCK_STATE_INCOMPLETE`，并且不会发出回收。显式 SQL `NULL` 的 `datacl`
表示默认的 `PUBLIC` 授权；缺少 `datacl` 不是这种情况。非空的设置、连接数上限和对象
ACL 属于有效前像。归还按 `apply_order` 的逆序进行，交还 `PUBLIC` 以及原先持有
`CONNECT` 的每个角色，然后归还记录的设置和连接数上限。模式和表 ACL 予以保留，因为
加锁不会改动它们；空的对象 ACL 列表会被拒绝。逆序和维护库在第一条归还语句之前检查。
锁语句失败时，包括失败类型为 `BackupError`，已经回收的库按逆序补偿。某一次补偿
失败不会跳过其余数据库；拒行码是 `EXTERNAL_PG_LOCK_PARTIAL`，返回状态记录已执行的库。
该补偿是尽力而为，并不保证每一项授权都已经回到原样。

排空只在三字段停服屏障闭合之后执行：每个被围栏的服务都必须在 `locked` 中给出布尔
`true`，`open` 为空，并且观测一致（`running` 为 false、`status` 为 `exited`、
`restart_policy` 为 `no`）。唯一的排空语句是
`datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)`，
绑定顺序为 `(managed_dbs, managed_roles)`。禁止使用 `IN (...)`。丢掉 `datname` 或
`usename` 会碰到同一实例上无关的数据库 `B`。`pg_terminate_backend` 返回 `false`、
`null` 或缺失时为 `EXTERNAL_PG_DRAIN_INCOMPLETE`。数据库 `B` 在加锁前、期间和归还后
都保持可连接、可写。只查目录的探测不能作为这一事实的证据。

重建在第一次 `up` 之前校验 `rollback-compose-<tx_id>.yml`：服务集合必须与围栏一致
（空的 `services`、缺少服务或多余服务是 `ROLLBACK_COMPOSE_DRIFT`），每个服务保持
`pull_policy: never` 和回滚标签，全部已记录镜像必须存在，并且每个回滚标签必须解析到
记录的 `image_id`（`ROLLBACK_IMAGE_MISSING`），然后才允许 `up`。Compose 的调用顺序是
`-f <live compose> [-f <existing overlays>] -f rollback-compose-<tx_id>.yml`。
`compose up -d` 不会打印新容器 ID。该 ID 来自 `docker compose ... ps -q <service>`，
并且必须是唯一一个不同于停服前 ID 的值。随后 inspect 该 ID。`.Image` 必须等于记录的
镜像 ID，否则拒行为 `BACKUP_IMAGE_DRIFT`。

本卡 `backup` CLI 入口保持关闭（`BACKUP_NOT_YET_ENABLED`，退出码 78）。
`backup verify` 保持 `BACKUP_VERIFY_NOT_YET_ENABLED`。

#### 隔离导出与溯源剥离（DL-67）

内置 PostgreSQL 导出绝不通过运行中的服务读取现役数据目录。`PGDATA` 被冻结为新分配且
与源目录不相交的 `0700` 副本（文件 `0600`），并保留 `pg_wal` 这类空目录。克隆目标不得
等于源目录、位于源目录之内或包含源目录；已存在的非空目标会被拒绝，且不改变源目录的
模式或内容。已存在的空目标会被强制为 `0700`。`PGDATA` 内任何符号链接（包括 `base/`
与 `global/pg_control`）都以 `PGDATA_SYMLINK` 拒绝，而不是丢弃或跟随。无法列出的目录
会使复制中止，不会省略该不可读条目。仍含 `postmaster.pid` 的源目录以
`PGDATA_NOT_FROZEN` 拒绝。`isolated_pg_export` 随后要求该已存在的 `0700` 克隆，拒绝
符号链接以及与现役数据目录重叠的目录，并在该可写私有副本上启动隔离 PostgreSQL
服务：`--network none`、与克隆绑定及 `postgres -D` 一致的
`-e PGDATA=/var/lib/postgresql/data`、`-c listen_addresses=` 与私有 unix socket 目录。
已暂存的 `postgres:18.7-alpine3.24` 入口否则会把 `PGDATA` 默认到
`/var/lib/postgresql/18/docker`。就绪等待最多 140 次、每次 0.5 秒，约 70 秒。
`pg_isready -U` 成功且 `.s.PGSQL.5432` 存在后，经该 socket 用
`pg_dump -Fc -d <database> -U <user>` 导出全部启用库。部署超级用户是 `mega2`。
空数据库列表以 `PG_DATABASES_EMPTY` 拒绝。每次尝试写入新的独占输出目录，因此先前
运行留下的陈旧 `.dump` 不能满足后续尝试。核验转储文件。容器名是
`mega2-backup-pg-` 加随机令牌，而不是只用 pid。一旦尝试启动，即使 `docker run -d`
以 rc 125 这类失败返回或抛出异常，也会对该名称执行 `docker rm -f`，并容忍容器不存在。
导出本身成功但清理失败时为 `EXPORT_TEARDOWN_FAILED`。导出已经失败时保留主错误码，
并附上清操作、容器名与清理错误：不发布端口、不使用宿主网络、不发起对外连接。

RustFS 数据以同样方式冻结为不相交、无符号链接的 `0700` 克隆。原生 Linux 上 RustFS
镜像以 `10001:10001` 运行。安装者为 root 时，克隆会改成该属主；非 root 安装者则保留
安装者身份并记录该属主。`isolated_rustfs_export` 拒绝不是这种克隆的目录，包括
`0755` 的现役数据目录，并拒绝与现役目录重叠。隔离副本以摘要钉定的
`rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c`
服务启动，可写私有克隆挂到 `/data`，并使用 `--network none`、`RUSTFS_ACCESS_KEY`、
`RUSTFS_VOLUMES=/data`、`RUSTFS_UNSAFE_BYPASS_DISK_CHECK=true`，以及同样的
140 次、每次 0.5 秒就绪预算，对应 Compose 中 RustFS 的 10 秒启动期加 30 次、每次
2 秒的重试。服务密钥以不带值的 `-e RUSTFS_SECRET_KEY` 传入，值由 docker 驱动放在
进程环境中，不进入 argv。`:latest` 或 `mega2-rustfs` 这类未钉定标签以
`IMAGE_NOT_PINNED` 拒绝。摘要钉定的客户端
`rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a`
共享该容器网络（`--network container:<id>`），以安装者 uid 运行以便写入 `0700`
导出目录，设置明确的别名、凭据与 `http://127.0.0.1:9000` 端点，并把每个精确 S3 键
流式写入 `objects/<oid>`。键只通过 `RUSTFS_OBJECT_KEY` 传递；客户端执行
`rc cp -- "isolated/<bucket>/$RUSTFS_OBJECT_KEY" "/export/objects/$1"`，因此以 `-`
开头的键不会被解析成开关。客户端密钥从 stdin 读取，不进入 argv。对象按大小写敏感的
键以字节序排序，并以不透明 ID（`o000001`……）索引封装，因此 `Bucket/A` 与
`bucket/a` 是两个不同条目，且 ID 序列可复现。重复键以 `RUSTFS_DUPLICATE_KEY` 拒绝。
清单 `size` 必须存在且为非负整数；缺失的 size 不会被当成零，真实的零字节对象可以
接受。缺失 size 或 sha256 为 `RUSTFS_LISTING_INCOMPLETE`。写出对象的大小与 sha256
必须与清单一致（`RUSTFS_EXPORT_MISMATCH`）。每次尝试使用新的独占输出目录，归档成员
严格由当前索引导出。归档携带不透明对象文件以及 `{oid: {key, size, sha256}}` 索引
成员。缺失的不透明输出以 `RUSTFS_EXPORT_MISSING` 失败。客户端使用 `--rm`。只有隔离
RustFS 服务的拆除会用 `docker rm -f` 核验，包括启动失败或启动异常之后，容器名为
`mega2-backup-rustfs-` 加随机令牌。

外部 S3 桶按备份必须区分的形态分类。`versioned` 与 `object_lock` 必须是明确的布尔值；
已版本化且未锁定的桶还必须提供布尔值 `destructive_replay`。缺失或非布尔能力以
`EXTERNAL_S3_UNKNOWN_SHAPE` 拒绝。无锁且未版本化的桶允许导出；开启版本化且重放不
破坏无损的桶仍放行；破坏无损重放的版本化在写盘前以
`EXTERNAL_S3_DESTRUCTIVE_REPLAY` 阻断；对象锁定桶同样在写盘前以
`EXTERNAL_S3_OBJECT_LOCK` 阻断，包括真实的“已版本化且锁定”形态。
`require_external_s3_export` 不会创建或写入 `output_dir`；被拒绝的桶会让尚不存在的
输出目录保持不存在。判据矩阵在“放行判定与独立要求判定不一致”时计一次偏差，要求的
偏差数为零。

源端 `.mega2-authority.json` 不会留在归档根目录：载荷枚举保留该文件并拒绝符号链接，
组装时仅在其字节与规范成员一致后才剥离。完整备份只保留一份只读的
`provenance/.mega2-authority.json`（`0400`），并标记为 `provenance-only`。该分类只
保留给这个确切名称。权威内容冲突以 `AUTHORITY_CONTENT_MISMATCH` 拒绝。
`require_provenance=True` 仅在该规范 `0400` 成员确实存在时成功。手工构造的溯源成员
会被强制为 `0400`。多于一份溯源成员、把 `provenance-only` 标在其他名称上，或已剥离
权威文件却没有溯源成员，都以 `AUTHORITY_OUTSIDE_PROVENANCE` 拒绝。仅组件归档可以省略
溯源。绝对路径、`..`、空名与 NUL 成员名一律拒绝，保留名 `manifest.json` 与重复的规范
成员名也拒绝。归档本身从创建起即为 `0600`：先写入同目录独占暂存文件，摘要与大小取自
该暂存文件，然后才在按目标加锁的情况下原子替换发布，因此失败重试不会截断既有备份，
符号链接目标也会被拒绝。返回的摘要描述的是本次调用暂存的字节。归档始终以索引成员开头。

本卡两个 CLI 入口均保持关闭：`backup` 以 `BACKUP_NOT_YET_ENABLED`、`backup verify`
以 `BACKUP_VERIFY_NOT_YET_ENABLED` 拒行。`./deploy-local.sh backup` 由 `py/app.py` 的
`cli_main` 门控表拒绝；直接进入 `backup_restore.main` 时，在对应开关仍为 false 的情况
下返回相同错误码。

#### 尾检与 bundle_kind 界定（DL-88）

导出在被视为完结之前先做核验。`0600` 的 `.tar.gz` 归档纳入 Redis 持久化快照。
`dump.rdb` 与 AOF 文件即使源文件权限更宽，也以 `0600` 成员存入。空的 Redis 目录以
`REDIS_PERSISTENCE_MISSING` 拒收。符号链接以 `ARCHIVE_SYMLINK` 拒收，而不是跳过。
AOF 清单指向缺失分段时以 `REDIS_PERSISTENCE_INCOMPLETE` 拒收。

排空之后采集的每个 `t0` 摘要都会再读成 `t1`：

- 每个受控容器的三字段摘要（`id`、`image_id`、`status`），按记录的容器 id 检查，
  并复查每个记录为不存在的服务仍然不存在；
- bind 树摘要，包含相对路径、条目类型、权限位、符号链接目标、大小与内容哈希，
  以及根目录本身、目录与符号链接；
- `/var/lib/mega2` 下 POSIX 写位（`0o222`）摘要，含根目录自身；
- 外置 PostgreSQL 每个受管库的 `tup_inserted`、`tup_updated`、`tup_deleted`
  计数，以及该库的 `stats_reset` 时间戳。两次采样必须覆盖同一受管集合。只递增
  提交计数而元组计数不变，属于只读提交，予以放行。

任一漂移都以 `BACKUP_CONSISTENCY_VIOLATED` 拒收：容器字段变化、容器出现或消失、
bind 权限或内容变化、写位翻转、元组计数变动、统计行缺失，或 `stats_reset` 被改动。
`run_consistent_export` 执行 `t0 -> export -> t1`。采集失败或尾检拒收时，先按
`apply_order` 逆序归还外置 PostgreSQL 前像，再抛出错误。若归还也失败，保留原来的
拒收，并附上归还错误。空的 `external_pg_lock_state` 以
`EXTERNAL_PG_LOCK_STATE_MISSING` 拒绝，且不执行任何 SQL。

`bundle_kind="backup"` 标记运维备份，`"drill"` 标记演练包。本卡写明这一分界。
正式归档标记、纳入 `/var/lib/mega2`，以及尾检拒收后删除半成品 `.tar.gz`，由
DL-130 交付。本卡 `backup` CLI 仍关闭（`BACKUP_NOT_YET_ENABLED`），在 DL-131
开放。`backup verify` 保持 `BACKUP_VERIFY_NOT_YET_ENABLED`。

#### bundle 类型、runtime 载荷与中止清理（DL-130）

正式导出把 `bundle_kind="backup"` 写入归档索引成员 `manifest.json`。
`assert_bundle_kind` 重新读取该标记，其他值（包括 `"drill"`）以
`BUNDLE_KIND_MISMATCH` 拒收。`0600` 的 `.tar.gz` 把 `/var/lib/mega2` 下每个普通
文件纳入 `runtime/var-lib-mega2/` 成员。嵌套路径予以保留；源文件即使是 `0644`
或 `0640`，归档成员也写成 `0600`。归档文件本身为 `0600`。运行目录中的符号链接以
`ARCHIVE_SYMLINK` 拒收，而不是跳过。空目录不作为单独成员入包；归档记录的是文件。

`write_archive` 先写独占的 `0600` 暂存文件，归档完成后再替换目标路径。
`export_formal_backup` 采集 `t0`，写入该正式归档，再采集 `t1` 并执行尾检。
`finalize_export` 对给定的前后快照执行同一尾检。尾检拒收时以
`BACKUP_CONSISTENCY_VIOLATED` 报错，删除本次操作发布的半成品 `.tar.gz`，fsync
父目录，并在错误抛出之前按 `apply_order` 逆序归还外置 PostgreSQL 前像。若删除或
父目录 fsync 失败，归还仍然执行，清理错误只在这次尝试之后才抛出。归档路径若是
符号链接则拒收且不跟随。缺失的归档对删除而言不是错误。空的
`external_pg_lock_state` 以 `EXTERNAL_PG_LOCK_STATE_MISSING` 拒绝，且不执行任何
SQL。

本卡 `backup` CLI 仍关闭（`BACKUP_NOT_YET_ENABLED`），在 DL-131 开放。
`backup verify` 保持 `BACKUP_VERIFY_NOT_YET_ENABLED`。

#### 停服前的回滚文件与三字段屏障（DL-129）

遗留的 `backup-fence-state.json` 绝不被覆写：围栏状态以独占方式打开，文件已存在时以
`BACKUP_FENCE_STATE_PRESENT` 拒行。

停服窗口开始前，每个存在容器都会为其镜像打上回滚标签
（`mega2-rollback:<tx_id>-<service>`）并记入围栏状态，同时写出固定的
`rollback-compose-<tx_id>.yml`（`0600`）。该文件在停服前一次性生成，把每个服务钉在
记录的镜像 ID 上，而不是可变的标签。

停服窗口本身对每个容器执行三字段屏障：`docker update --restart=no`、`docker stop`、
`docker inspect`。只有三个字段全部一致时容器才算锁闭：未在运行、重启策略为 `no`、
状态为 `exited`。任一容器留下未闭字段即以 `BACKUP_BARRIER_OPEN` 拒行。

本卡 `backup` CLI 入口保持关闭（`BACKUP_NOT_YET_ENABLED`）。

#### 外置 PostgreSQL 封锁、限定作用域踢除与固定重建（DL-73）

对受管库新连接的封锁只使用单一机制：`REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC`，
每个受管库一条语句，按 `apply_order` 顺序执行。不使用其它任何手段——既不设
`ALLOW_CONNECTIONS false`，也不做角色级回收——因此复原需要归还的就是首次回收前捕获的
ACL 全前像。

容器停止后，用一条限定作用域的语句踢除残留会话：

`SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = ANY($managed_dbs) AND pid <> pg_backend_pid() AND usename = ANY($managed_roles)`

作用域始终是这两个 `= ANY(...)` 谓词。`IN (...)` 列表或裸库名筛选会误伤同实例无关库
`B` 的会话，而 `B` 在整个封锁期间必须保持可连接、可写入。

退出复原严格按 `apply_order` 逆序归还全量前像，且每条语句只指向受管库，维护库 ACL 全程
零触碰。重建路径依 `rollback-compose-<tx_id>.yml` 重建受管容器：缺镜报
`ROLLBACK_IMAGE_MISSING`，组合文件与围栏状态漂移报 `ROLLBACK_COMPOSE_DRIFT`，重建后
容器 `.Image` 必须等于 `recorded_image_id`，否则报 `BACKUP_IMAGE_DRIFT`。

#### 两阶段提交复核与 PG 物理身份（DL-105）

本卡不开放 `backup`；CLI 在 DL-131 开放，`backup verify` 在 DL-115 之前保持关闭。

`run_guarded_export` 是内部序列：按作用域排空会话，随后复核 `pg_prepared_xacts`
（`phase=drain`），把物理身份采集进 `pg-physical-identity.json`（`0600`），再执行
`t0 -> export -> t1` 并做第二次预备事务复核（`phase=tail`）。任一点存在未决的预备事务
即以 `EXTERNAL_PG_PREPARED_XACTS_PRESENT` 拒行。计数必须是恰好一个非负整数：空结果、
`NULL`、字符串或缺列都是 `EXTERNAL_PG_PREPARED_XACTS_UNKNOWN`，绝不当作零。

身份文档含 `schema = "mega2.pg-physical-identity.v1"`、`captured_at`、非空的文档级
`system_identifier` 与 `has_mst2_physical_identity_binding`。每个数据库条目记录
`datname`、`oid`、`database_oid`、`system_identifier`，布尔字段
`mst2_metadata_namespace`、`mst2_metadata_family_identity`、
`has_mst2_physical_identity_binding`，以及 `source_fingerprint`、
`namespace_database_oid` 和 `namespace_database_name`。每个受管库都通过各自的连接读取，
该连接必须报告 `current_database()` 等于请求的库名，并且集群 `system_identifier` 相同。
采集器先定位 `mst2_metadata_namespace`，从 `qualified-v1` 命名空间行读取 `metadata_schema`，再从该 schema 读取
`mst2_metadata_family_identity`。两次读取都带 schema 限定。表不存在，或命名空间行的
`database_oid`/`database_name` 与当前库不一致时，记为未绑定。绝不使用 `pg_trigger`。
文档级标志是逐库 `any()` 聚合；校验器拒绝缺失的集群标识，以及与自身数据库不一致的文档。

`run_guarded_export` 要求提供可调用的服务恢复动作，并且停服屏障恰好覆盖全部现存服务。
排空之前以及每次尾检基线都会重新 inspect 每个已围栏容器 id，并要求三个屏障字段表明容器已停止、
以 `restart=no` 锁定且未被替换。仍在运行、已重启或已被替换的容器会被拒绝，即使之后两次采样彼此一致。
受管库列表只冻结一次，对照 `apply_order`、锁前像和非空角色作用域，两次预备事务复核都使用这份冻结列表。
恢复用的 `try` 从排空之前开始，因此排空阶段的预备事务、身份文件写入失败或之后的任何异常，
都会先独立归还完整 PG 前像并执行服务恢复，再重新抛出原始错误。缺少恢复动作时仍归还前像；
空前像绝不会被报告为已归还。

`recover_backup_failure` 在任何 Docker 调用之前，把固定组合文件与围栏的确定性渲染结果对照：
文件漂移、空的 `services:`，或解析后的 `image:` 为 `:latest`，都会在零容器变更下拒行。
仅仅在环境变量值里出现 `:latest` 不会被当成镜像钉。compose 成功后必须替换已记录的容器 id，
并且服务处于运行状态；重启策略随后施加到这个新 id。某一个重建或策略归还失败时，其余服务仍会尝试，
并汇总全部失败。固定回滚文件以 `com.docker.compose.service` 标签作为服务键，`container_name` 单独保留，
并写回记录的 command、entrypoint、user、工作目录、healthcheck、标签、网络别名和挂载，
包括只读挂载，以及声明为 `external: true` 的命名卷。字面量 `$` 会转义为 `$$`。
Docker 驱动只需提供 `run`。重启策略按记录精确归还，包括 `fence_state_document` 从
`MaximumRetryCount` 写入 `restart_limits` 的有界 `on-failure:<n>` 重试次数。
`shared_latest_touched` 由记录下来的 Docker 调用推导，而不是常量。服务恢复与 PG 前像归还
是两个独立步骤：`run_guarded_export` 在其中一个失败时仍会尝试另一个。

身份采集把目录 OID 规范成整数。命名空间行与其 family 行必须在 `storage_uuid`、`core_schema_oid`
和 `namespace_uuid` 上一致；互相矛盾的证据会被拒绝。命名空间表只要有行，包括合格行之前写入的
`generic-v1` 行，`mst2_metadata_namespace` 即为真。绑定仍要求合格行以及一致的表标志。

#### 开放的备份工作流（DL-131）

`BACKUP_CLI_OPEN` 只绑定一次，值为 `True`。`DELIVERED_CLOSURES` 包含 131，并且
`LIFECYCLE_HANDLERS` 登记了 backup 处理函数，因此
`./deploy-local.sh --non-interactive backup --dry-run` 是开放入口，并打印
`BACKUP_DRY_RUN_PREFLIGHT`。`backup verify` 在 DL-115 之前保持关闭。DL-105 没有开放任何入口。

`--keep-stopped` 以 `DEPRECATED_FLAG_REJECTED` 拒行。`--target-server-address` 以
`UNKNOWN_ARGUMENT` 拒行：公开的 `backup` 路由没有服务地址重绑定步骤，因此该参数被拒绝，
而不是被静默忽略。没有目标路径的 dry-run 仍打印该标记并以 0 退出。
给出目标路径的 dry-run 检查目标尚不存在且父目录可写，检查失败时以非零退出。公开的
`backup <dest>` 只接受绝对目标路径。相对词如 `verfy` 以 `UNKNOWN_SUBCOMMAND` 拒行。

dry-run 绝不会在真实运行必然拒行时报告成功。除目标路径检查外，它还报告
`drivers_wired`、`fence_state_absent`、`lock_state_absent` 与 `export_sources`：
残留的 `backup-fence-state.json` 或 `external-pg-lock-state.json`、缺失的
`MEGA_BACKUP_PG_DSN`、或缺失的 PGDATA、Redis、RustFS 目录都会使 `ok` 为假并以非零退出。
规范预检的拒行会写进同一份载荷，而不是被吞掉。

变更备份要求非空的 `MEGA_BACKUP_MANAGED_ROLES`，并在停止任何容器之前检查部署清单。
未设置 `MEGA_BACKUP_MANIFEST` 时，清单默认为权威根下的 `deployment-manifest.json`。
同一轮预检检查 PostgreSQL 客户端（`psycopg` 或 `psycopg2`）、连通性、`REVOKE CONNECT` 权限、
共享角色作用域和 `pg_prepared_xacts`。`REVOKE_CONNECT_SQL` 连接 `pg_database` 与 `pg_roles`。
`SHARED_ROLE_SQL` 选择已连接成员 `m2.rolname`。与受管库重叠的 `maintenance_db` 在围栏或任何 SQL
之前拒行。必需的站点输入是 `MEGA_BACKUP_PG_DSN`、`MEGA_BACKUP_BIND_ROOT`、
`MEGA_BACKUP_MEGA2_ROOT`、`MEGA_BACKUP_PGDATA`（或 `MEGA2_POSTGRES_DIR`）、
`MEGA_BACKUP_REDIS_DIR`（或 `MEGA2_REDIS_DIR`）以及 `MEGA_BACKUP_RUSTFS_DIR`
（或 `MEGA2_RUSTFS_DIR`）。可选输入是 `MEGA_BACKUP_MANAGED_DBS`、
`MEGA_BACKUP_MAINTENANCE_DB`、`MEGA_BACKUP_SERVICES`、`MEGA_BACKUP_PROJECT`、
`MEGA_BACKUP_PG_IMAGE`、`MEGA_BACKUP_PG_ROLE` 和 `MEGA_BACKUP_ANCHOR_IMAGE`。
`MEGA_BACKUP_MANAGED_DBS` 默认为 `mega2,megaui`，与随包发布的 megaui Compose 模板一致。
`storage-only` 部署只创建 `mega2` 数据库，因此必须设置 `MEGA_BACKUP_MANAGED_DBS=mega2`。

安装器的权威根是 `$DEPLOY_DIR/secrets/<project>`，默认部署目录是 `~/.mega2`。
`site_drivers()` 使用同一权威根，因此 `deployment-manifest.json` 与 `install.lock`
就是安装器已经持有的文件。备份窗口先取得 `install.lock`，然后在任何残留检视或预检**之前**
取得**双**操作锁——运行态 `mega2-lock-<project>` 容器与 `$AUTHORITY_ROOT/.lock` `flock`——
并在整轮运行结束前一直持有三者。`install.lock` 被持有时以 `BACKUP_INSTALL_LOCK_HELD` 拒行，
`.lock` 被持有时以 `BACKUP_PROJECT_LOCK_HELD` 拒行。权威检视使用 Docker 适配器与期望项目运行，
因此 `manifest.py` 中的 Docker 残留扫描与双锚核验都会执行。残留围栏、孤立的
`rollback-compose-*.yml` 文件或孤立的 `mega2-rollback/<project>/...` 标签，会在本次写入自有围栏
之前以 `RESIDUAL_FENCE_STATE` 拒行。取得锁之后的顺序是
`REVOKE CONNECT`、停服屏障、会话排空和 `pg_prepared_xacts`。容器按 Compose 项目与服务
标签解析。裸名称仅在无标签或属于同一项目时接受；外来项目标签以 `BACKUP_CONTAINER_FOREIGN`
拒行。除确认缺席以外的 inspect 失败会拒行；仍在运行的写者绝不会被记为缺席。原始
`State.Running` 必须是布尔值。停止、inspect、策略归还和重启都使用已记录的容器 id，
而不是可复用的名称。被替换的容器以 `BACKUP_CONTAINER_REPLACED` 或 `BACKUP_BARRIER_OPEN`
拒行，并且不会按先前快照被启动。

在第一次打标、改 ACL 或停服之前，先对导出器本身做预检。路由解析 `postgres` 容器，
证明 `PGDATA` 是它的挂载之一（否则报 `PGDATA_SOURCE_UNPROVABLE`），解析转储角色，
选定隔离镜像，证明 RustFS 与 Redis 布局，并对每个受管库核查表、序列、RLS 与 ACL 证据
以及物理身份。无法连接的库，或能力证据缺失的库，会以 `BACKUP_EXPORTER_UNAVAILABLE`
在改动任何对象之前拒行。

`MEGA_BACKUP_SERVICES` 默认为 `mega2,rustfs`。除非列入该名单，Redis 以及 UI 服务
`megaui-next`、`megaui-collab` 保持运行。Redis 持久化文件先复制到私有快照；复制期间源文件若变化，
以 `REDIS_SNAPSHOT_TORN` 拒行。归档只读取这份冻结快照。

`run_backup` 拒绝已存在的归档，也拒绝已存在的 `external-pg-lock-state.json`。它以 `O_EXCL`
取得围栏，独占预留 `.backup-stage-<tx_id>` 与 `.backup-export-<tx_id>`，并且绝不删除
本次调用没有创建的目录。它独占预留 `rollback-compose-<tx_id>.yml`，文件一经创建立即记录所有权，
写入或 fsync 失败时删除该未完成文件。冲突的回滚标签以 `BACKUP_ROLLBACK_TAG_EXISTS` 拒行。
除确认缺席以外的镜像 inspect 失败以 `ROLLBACK_TAG_INSPECT_FAILED` 拒行，并且不会覆盖已有标签。
清理只在 inspect 确认回滚标签仍指向已记录镜像 id 之后才删除它。归档先暂存，暂存文件经过 fsync，
再用硬链接发布，因此运行中途出现的目标不会被替换。遇到 `EXDEV` 时，字节复制到目标文件系统上
独占创建的兄弟文件、fsync 后再链接；预先存在的 `.<name>.publish` 文件保持不动。最终名称绝不会
被打开做半成品拷贝。已存在的目标目录保持原有模式。

每一个回滚标签意图都在 `docker tag` 之前落盘，并在之后对账——既在打标循环内（该循环捕获
`BaseException`，包括打标与确认之间的中断），也在 `cleanup_owned_artifacts` 内。
未决意图以 `BACKUP_RECOVERY_INCOMPLETE` 拒行并保留围栏，直到对账成功，
因此孤立的回滚标签总能被重新找到。

默认归档由隔离导出器生成，而不是占位内容。内置库**绝不**通过现役连接转储：
`fence_builtin_pg_source` 解析 `postgres` 容器、证明 PGDATA 挂载、停止该容器、
核实它已不再运行，并在 `postmaster.pid` 仍然存在时以 `PGDATA_LIVE` 拒行。
只有在此之后才对该围栏源取一份新的 `0700` 副本，并在其上以 `--network none`
运行 `isolated_pg_export`。转储角色来自容器的 `POSTGRES_USER` 或 `MEGA_BACKUP_PG_ROLE`；
缺少角色时以 `PG_ROLE_UNRESOLVED` 在停服之前拒行。若 `system_identifier` 或数据库 oid
与已采集的 `pg-physical-identity.json` 不一致，则以 `PG_EXPORT_IDENTITY_MISMATCH` 拒行。该文档记录
`schema`、`captured_at`、`system_identifier`、`has_mst2_physical_identity_binding`，以及每个库的
`datname`、`oid`、`database_oid`、`namespace_database_oid`、`namespace_database_name`、
`system_identifier`、两张元数据表标志、绑定标志和 `source_fingerprint`。
官方 PostgreSQL 18 位于 `18/docker` 的数据目录会在挂载前解析，默认镜像跟随
`PG_VERSION`（18 使用 `postgres:18.7-alpine3.24`）。`isolated_pg_export` 在该可写副本上以
`--network none` 启动临时 `postgres`，等到 Unix 套接字出现且 `pg_isready` 成功，核对
`current_database()` 与同一集群身份，再在该临时容器内通过 `docker exec` 运行 `pg_dump`，
并且只删除本次创建的临时容器。它为每个受管库写入一份 `pg/<database>.export`。
随后归还容器的重启策略，并且仅当它原先在运行时才重新启动。

本机没有本地 `PGDATA` 的远程 PostgreSQL **不受**本路由支持：导出需要本地内置集群的围栏物理副本，
因此仅有远程 DSN 而没有本地数据目录的部署会以 `BACKUP_EXPORTER_UNAVAILABLE` 拒行。

`isolated_rustfs_export` 把元数据与载荷分开存放：对象按不透明 ID 存于
`rustfs/objects/<opaque-id>`，生成的索引写成 `rustfs/metadata/opaque-index.json`，
因此任何生成文件都不可能覆盖源对象。每个被索引对象的大小与摘要都会与归档字节核对，
并在发布前再次核对。符号链接或非普通文件以 `RUSTFS_LAYOUT_UNSUPPORTED` 拒行；
与索引不再一致的对象以 `RUSTFS_OBJECT_MISMATCH` 拒行。
`redis_persistence_members` 打包冻结后的 Redis RDB 或 AOF 快照。任一必需导出器不可用时拒绝发布。
归档成员的摘要与大小按有界块重算，转储格式检查只读取转储头，因此核验绝不会把整个成员读入内存。
成功要求每份转储非空、带有 PostgreSQL 转储头、并与归档摘要一致，且归档内身份
文档必须与采集结果完全一致，包括 `captured_at`。`datacl` 可以是列表，也可以是 PostgreSQL 数组
文本；无法识别的 ACL 形态以 `EXTERNAL_PG_ACL_UNREADABLE` 拒行。

源端 `.mega2-authority.json` 被排除在普通遍历之外，改经溯源助手处理。它必须恰好出现在一个位置、
是普通文件且模式为 `0400`；出现在两个位置以 `AUTHORITY_ARTIFACT_AMBIGUOUS` 拒行，
模式不符以 `AUTHORITY_ARTIFACT_MODE` 拒行。归档成员是
`provenance/.mega2-authority.json`，分类为 `provenance-only`；任何进入普通载荷的权威制品都会拒绝发布。

`REVOKE` 与 `GRANT` 中的数据库名会加引号，因此 `Sales` 与 `sales` 保持区分。预检阶段的预备事务检查发生在停止任何容器之前。尾检 `pg_prepared_xacts` 拒行时删除已暂存归档，并且不会发布。

封锁只执行 `REVOKE CONNECT ... FROM PUBLIC`。每条语句之前先落盘进行中的数据库，语句之后再落盘已应用前缀。
丢失确认或 `KeyboardInterrupt` 会按前像核对该进行中的数据库。结果不确定时保留锁证据。任何失败，
包括非 `BackupError` 异常，都会独立尝试半成品清理、PG 归还和服务恢复。重启策略归还与按记录启动
都会尝试每一个现存服务并汇总失败。恢复绝不创建记录为缺席的服务，也绝不执行 `compose up`。
这条公开恢复路径不同于 DL-105 的 `recover_backup_failure`，后者仍按记录的回滚组合文件重建。

只要设置了 `MEGA_BACKUP_PG_DSN`，`site_drivers()` 就返回 PostgreSQL 适配器，并从环境读取站点根路径。
每个受管库都在该 DSN 上以自己的库名打开，URI 查询参数如 `host=/run/pg` 仍附着在该库上。未提供围栏的
变更备份会 inspect `mega2` 与 `rustfs`，或 `MEGA_BACKUP_SERVICES` 中的名称；除确认缺席以外的
inspect 失败会拒行。dry-run 不 inspect 容器。Docker 超时或其他非 `BackupError` 失败以 JSON
`BACKUP_FAILED` 返回。清理会检查每一次 `docker image rm` 的结果，并且只在 `tx_id` 仍匹配时删除围栏。
成功备份之后，以及完整复原的失败之后，围栏、回滚组合文件、回滚标签、锁状态文件、暂存目录和导出目录
都不残留。服务重启与 PostgreSQL 前像归还仍是分开的步骤：服务启动失败不会跳过 `GRANT`/`REVOKE`
归还，归还失败也不会跳过对记录为 `was_running == True` 的服务的重启。

#### `backup verify` 流式定内存校验与空卷试还原核心（DL-46）

`backup verify` 只打开一次 `.tar.gz`。解析任何成员之前，必须存在模式为 `0600` 的旁路文件
`<archive>.sha256`，并以 `O_NOFOLLOW` 打开。旁路文件大小取自该描述符，读出正文之前即检查。
缺失旁路文件以 `ARCHIVE_ANCHOR_MISSING` 拒收。大于 64 KiB 的旁路文件以
`ARCHIVE_ANCHOR_TOO_LARGE` 拒收，且不会把正文读入内存。JSON 嵌套超过 64 层，包括数千个括号
组成的旁路文件，以结构化错误拒收，而不是抛出 `RecursionError`。Python 入口的每一次拒收都以
退出码 2 结束。`bundle_kind` 不是 `backup` 时，在给出结论之前以 `BUNDLE_KIND_MISMATCH` 拒收。

校验器不把 gzip 流交给 `tarfile`。它按 64 KiB 窗口解压，并自行读取每个 512 字节头。
读完两个 tar 结束块之后，必须等到 gzip 解码器到达 EOF，并且只接受全零填充。即使旁路文件里的
归档摘要已按截断后的字节刷新，缺少 gzip 尾标仍以 `ARCHIVE_CORRUPT` 拒收。大于 64 KiB
的 PAX 或 GNU 扩展头，包括 40 MiB 的注释，在分配该正文之前即以
`ARCHIVE_EXTENSION_TOO_LARGE` 拒收。PAX 的 `size` 与 `mtime` 必须是有限的精确整数：`0.5`
会被拒收，`inf` 或 `1e999` 以结构化错误拒收，而不是抛出 `OverflowError`。第一个逻辑成员必须是
唯一的 `manifest.json` 索引，模式 `0600`，mtime 为 `0`。旁路文件记录索引摘要与归档摘要。
`manifest.json` 被改动一个字节即以 `ARCHIVE_INDEX_TAMPERED` 拒收。每个载荷成员在流式读完时
立即对照索引核验。索引中的 `size` 与 `mode` 必须是整数；`1.5` 是 `ARCHIVE_MEMBER_MISMATCH`，
不会被截断后当作匹配。载荷被篡改即以 `ARCHIVE_TAMPERED` 拒收。gzip 流之后的尾随字节会改变
归档摘要，并以 `ARCHIVE_ANCHOR_MISMATCH` 拒收。读取期间替换文件 inode 则以 `ARCHIVE_REPLACED`
拒收。`chunk` 必须是 1 到 1 MiB 的整数。默认校验块大小是 64 KiB。

写入器与校验器共用同一套索引验收。紧凑索引大于 8 MiB 时以 `ARCHIVE_INDEX_TOO_LARGE` 拒收。
在信任索引之前，统计 UTF-8 字符数、CPython 字符串宽度，以及引号外的 JSON 结构。字符串里的
逗号不按结构计费。拒收码是 `ARCHIVE_METADATA_EXPANSION`。`run_backup` 在停止屏障之前执行同一
检查，因此不可校验的索引不会先造成停机。载荷分块流动，不会整段留下。清单从滚动窗口解析，
不会整份缓存。

本卡交付的离线入口是 `./deploy-local.sh --stream-verify <archive>`。该进程不导入
`backup_restore` 或 `app`，也不编译完整备份模块。它打印一份 JSON，其中包含归一化后的绝对
高水位常驻内存；在 Darwin 与 Linux 上，大载荷、接近上限的元数据，以及多成员索引与载荷同时
存在时，该 RSS 都严格低于 32 MiB。公开的 `backup verify` 保持关闭；`--stream-verify` 是本卡
的离线测量入口。
归档与旁路文件使用独占名称暂存、fsync，并作为一对发布；同一目录上的发布者互相串行。发布
过程根据磁盘上的 `.prev` 与 `.prev-anchor` 名称，在中断或突然退出后恢复，包括第一次改名之后
的中断。恢复只处理本次拥有的 `.<archive>.<nonce>.partial`、`.anchor`、`.prev` 与
`.prev-anchor` 名称。暂存旁路文件存在时，`publish_staged_archive` 先校验这一对，再发布两个
名称，串行化目标发布，fsync 目标目录，并且只回滚本次发布自己创建的文件。没有旁路文件的
暂存归档仍走 DL-131 的发布路径。

正式导出写入 `vault/trial-marker`，值为已知的未绑定标记 `mega2-unbound-trial-marker`。
`default_export_members` 包含该成员，因此产品写出的未绑定归档可以进入试还原。校验器按
DL-105 的文档契约读取 `pg-physical-identity.json`。身份文件不可读即拒收。当
`has_mst2_physical_identity_binding` 为真时，离线结论为 `ARCHIVE_INTEGRITY_ONLY`，且
`rollback_proven: false`。已给出且未绑定的文档输出 `ARCHIVE_INTEGRITY`。缺失身份文档时输出
`ARCHIVE_INTEGRITY_UNKNOWN`：绑定状态未知，而不是“没有绑定”。

DL-46 的试还原核心把归档中的 Vault 标记放入全新隔离卷，再按已核实的容器 ID 读回。这次读回
是针对注入驱动的试还原核心契约：标记写入全新卷，并由 `vault read` 返回。真实 Vault 仍属于
DL-132。它用占位镜像 `mega2-trial-image` 启动一次性容器（`--network none`，入口点 `mega2`，
参数 `service vault-serve`，这不是当前 mega2 的命令面）。容器必须只有一个可写卷挂载，名称是
试验卷，目标是 `/var/lib/mega2`。任何其他挂载，包括试验卷挂在别处同时又出现现役 bind，都会在
写入 Vault 之前以 `TRIAL_MOUNT_MISMATCH` 拒收。现役卷 `mega2_mega2-data` 不会被挂载。Vault 为 sealed、缺失、不匹配或返回非零即失败。真正的固定镜像启动、真实
Vault 以及 `rollback_proven` 属于 DL-132。物理重绑定和开放 `backup verify` CLI 属于 DL-115。
试还原要求已知且未绑定的身份文档。调用方目录的权限保持不变。已存在的名称会被拒绝。每次
创建都在 Docker 调用之前登记；启动失败但容器已经建出时，仍按已核实的 ID 和本次运行标签
清理。信号处理覆盖整个试还原的 SIGINT、SIGTERM 与 SIGHUP，而不只是清理阶段。调用方省略
现役服务名单时，核心从驱动解析当前容器名并比较这些摘要。运行前后比较现役容器摘要与现役卷的
inspect 记录。观察到现役数据变化即以 `TRIAL_LIVE_CHANGED` 拒收。
现役卷不会被挂载或删除。这次比较覆盖 inspect 元数据，以及驱动返回的内容摘要；它不会挂载
现役卷去哈希其中的文件。

只读矩阵包含 `backup.archive`。未配置归档的计划记录 `SKIP(no-archive-configured)`。未给路径
的直接调用抛出 `BACKUP_ARCHIVE_UNCONFIGURED`。配置了路径时，该用例调用离线校验器，并拒绝
非 backup 的 `bundle_kind`。该用例可通过直接 Python 计划到达。`test_runner.plan_from_config`
尚未传递 `backup`，因此在 runner 进入范围之前，已配置的归档不会经该 runner 可见。

本卡 `backup verify` CLI 入口保持关闭（`BACKUP_VERIFY_NOT_YET_ENABLED`；Python 门控退出码
为 2，`deploy-local.sh` 退出码为 78）。`backup --dry-run` 仍是 DL-131 已开放的入口。

#### 物理标识重绑定与开放 `backup verify`（DL-115）

`BACKUP_VERIFY_CLI_OPEN` 只绑定一次，值为真。`DELIVERED_CLOSURES` 包含 115，并且
`LIFECYCLE_HANDLERS` 登记了 verify 处理函数，因此
`./deploy-local.sh --non-interactive backup verify <archive>` 是开放入口。缺失归档以
`BACKUP_ARCHIVE_MISSING` 拒收，退出码为 2。`backup verify --dry-run --trial-restore`
在创建任何试验资源之前以 `TRIAL_DRY_RUN_FORBIDDEN` 拒收。

离线校验仍不能证明物理绑定归档可以还原。绑定归档报告 `ARCHIVE_INTEGRITY_ONLY`，且
`rollback_proven` 为假。证据完整的未绑定归档报告 `ARCHIVE_INTEGRITY`。
`manifest.extra.pg_identity_*` 不完整时报告 `ARCHIVE_INTEGRITY_LEGACY`，而不是未绑定。
文档绑定标志是 `any()` 聚合：默认 `mega2,project` 归档可以只绑定 `mega2`。每个数据库保留
自己的标志。`pg_identity_oids` 必须是完整的整数映射：不完整的映射报告
`ARCHIVE_INTEGRITY_LEGACY`；非映射、未知数据库键或非整数取值以
`PG_IDENTITY_METADATA_MISMATCH` 拒收。矛盾的绑定证据——聚合标志为假而某库已绑定，或命名空间
`database_oid` 与库 OID 不一致——同样以 `PG_IDENTITY_METADATA_MISMATCH` 拒收。

绑定归档的 `--trial-restore` 需要 `--target-server-address`、可选的
`--target-server-port`、固定试验镜像（`MEGA_BACKUP_TRIAL_IMAGE` 或 `MEGA2_IMAGE_ID`），以及
通过 `MEGA_BACKUP_TRIAL_DSN` 提供的**独立配置的试验专用 PostgreSQL**。试验 URL 没有回退：
绝不从 `MEGA_BACKUP_PG_DSN` 派生，因此缺失 URL 在任何 docker 调用之前即以 `MISSING_VALUE`
拒收。不是 postgres URL、解析为现役源端端点、或与归档目录记录的源端服务器地址相同的 URL，
会在复制任何数据库 URL 之前、在任何重绑定调用之前以 `TRIAL_TARGET_NOT_ISOLATED` 拒收。
安装器在具名并带标签的容器里对固定镜像做离线探测：

```
docker run --name mega2-rebind-probe-<id> --label mega2.trial-run=<run> --rm \
  --pull never --network none --entrypoint mega2 <pinned_image_id> \
  service rebind-storage-identity --help
```

帮助文本必须退出 0，并包含全部五个标志：`--database-url-fd`、`--target-server-address`、
`--target-server-port`、`--expected-identity-json` 与 `--mode`。缺少原语、占位镜像、探测超时
或客户端无法完成的探测都以 `MEGA2_IDENTITY_REBIND_UNSUPPORTED` 拒收。客户端超时并不能证明
守护端容器已退出，因此在超时与中断路径上都会用核实的 `docker rm -f` 加 `inspect` 缺位检查
清除探测容器；清除后仍残留则以 `TRIAL_CLEANUP_FAILED` 拒收。冻结模式是 `rebind` 与
`verify-only`。退出 0 返回 JSON 摘要，退出 22 为 `PG_IDENTITY_METADATA_MISMATCH`，退出 23 为
`REBIND_PRECONDITION_FAILED`，畸形 JSON 为 `IDENTITY_REBIND_FAILED`。

隔离试栈以 `--pull never` 在可达网络上启动固定镜像。试验库 URL 被复制进容器并在文件描述符 3
打开；安装器不会把该 URL 放到 argv。同一个数据库 URL 对两种操作都具有权威性：SQL Catalog
Oracle 通过宿主 PostgreSQL 客户端读取同一试验 URL，因此读到的正是原语改写的那个数据库；
Oracle 与重绑定不共享该 URL 的运行会以 `TRIAL_TARGET_NOT_ISOLATED` 或目录未变化被拒收。冻结的
Oracle 查询是 `to_regclass('mst2_metadata_namespace')`、`pg_database.oid`、`pg_namespace.oid`、
可空的 `pg_get_functiondef(to_regprocedure('mst2_route_scope_valid(text)'))` 以及
`mst2_metadata_namespace` 单行记录。可空查询让混合归档得以携带未绑定数据库：未绑定库既不得
暴露命名空间也不得暴露该函数，而已绑定库仍需要全部证据。`pg_namespace.nspname` 是拥有该表的
模式名，例如 `public`，而不是表名。函数必须形如 `<schema>.mst2_route_scope_valid(text)`，
并以精确的数字边界记号嵌入 `$CORE_OID$`；存储的 `core_schema_oid` 必须等于现役拥有模式的 OID，
后者不是数据库 OID。重绑定之前，还原出的目录必须仍记录归档的 `database_oid` 与库名（归档
来源）。重绑定之后，命名空间 `database_oid` 必须等于现役数据库 OID，且 `server_address` 与
`server_port` 必须存在并等于请求的目标地址与端口。安装器在重绑定前后各读一次 Oracle；即使
请求地址本来就一致、且原语报告 `rebound: true`，目录指纹未变化也一律拒收。直接 `UPDATE`、
`INSERT`、`psql -f` 与 `catalog-restore` 一律拒收。

试还原前后比较现役容器与卷摘要。发生变化以 `TRIAL_LIVE_CHANGED` 拒收。任何退出路径都会拆除
试验栈。连续两次启动、OID 扰动、写回持久化以及 `rollback_proven == true` 由下面的 DL-132 证明完成。

#### 试还原两次读回与 `rollback_proven`（DL-132）

带绑定的 `--trial-restore` 会启动名为 `dltest-trial-…` 的隔离 Compose 项目。唯一接受的
服务镜像是 `mega2`。镜像来自 `DL_TRIAL_IMAGES` 中的 JSON 对象；若该表缺失，也可使用已钉摘要的
`trial_image`。试验库 URL 仍是 DL-115 要求的独立配置 `MEGA_BACKUP_TRIAL_DSN`：绝不从
`MEGA_BACKUP_PG_DSN` 回退，缺失 URL 在任何 docker 调用之前以 `MISSING_VALUE` 拒收，指向现役源端
的 URL 在任何 docker 调用之前以 `TRIAL_TARGET_NOT_ISOLATED` 拒收。文档中的命令是：

```bash
MEGA_BACKUP_TRIAL_DSN='postgres://trial@trial-db:5432/mega2' \
DL_TRIAL_IMAGES='{"mega2":"mega2@sha256:<64 hex>"}' \
  ./deploy-local.sh --non-interactive backup verify --trial-restore \
  --target-server-address <host:port> <archive>
```

既没有 `DL_TRIAL_IMAGES`、也没有已钉试验镜像时，以 `TRIAL_IMAGES_MISSING` 拒收。JSON 无效或
不是对象时同样拒收。每个镜像必须是摘要钉或本地 `sha256:` 镜像 id。可变标签如 `mega2:latest`、
过短摘要，或 `# @sha256:` 注释后缀，都以 `TRIAL_IMAGE_NOT_FIXED` 拒收。镜像表里出现额外服务
也会拒收，因为隔离栈只接受 `mega2`。能力探针和 Compose 启动使用同一个已校验钉。冲突的
`trial_image` 覆盖会被拒绝。探针保持离线：`docker run --name mega2-rebind-probe-<id>
--label mega2.trial-run=<run> --rm --pull never --network none --entrypoint mega2
<pinned-mega2> service rebind-storage-identity --help`，并要求全部五个契约标志，其中包括
`--mode`。目标不支持时仍以 `MEGA2_IDENTITY_REBIND_UNSUPPORTED` 拒收，绝不改走主机 `PATH`
或直接改写目录的 SQL。探测超时与清理仍遵守 DL-115 的具名容器清除和 `TRIAL_CLEANUP_FAILED`
规则。只实现重绑定原语、缺少桩辅助命令的镜像是另一种失败：探针可以通过，随后的辅助步骤再拒收。
compose 文件会给镜像标量加引号，并写明 `container_name`、`pull_policy: never` 和
`network_mode: bridge`，启动使用 `--pull never`。`network_mode: none` 与 `internal: true`
一律拒收，因为文件描述符 3 上的重绑定必须能打开独立配置的试验 PostgreSQL。SQL Catalog Oracle
与该 fd-3 重绑定使用同一个 `MEGA_BACKUP_TRIAL_DSN`；绑定到其他 URL 的目录以
`TRIAL_TARGET_NOT_ISOLATED` 拒收。Oracle 查询仍是 DL-115 的可空
`to_regprocedure('mst2_route_scope_valid(text)')`，并保留 `core_schema_oid == namespace_oid`、
`<nspname>.mst2_route_scope_valid(text)` 签名、重绑定后必须存在的地址与端口，以及未绑定库仍定义
该函数时的拒收。

证明过程会把已校验归档复制到私有快照，再还原该快照，因此之后替换原路径不会改变写入字节。
它会还原 Vault 标记、归档摘要，以及每个数据成员的真实名称。元数据成员 `manifest.json`、
`pg-physical-identity.json` 和 `vault/trial-marker` 不是卷载荷。标记缺失以
`VAULT_VALUE_ABSENT` 拒收。成员字节经 `docker exec -i` 的标准输入以 base64 传输。卷成员名和
内容按数据处理，不按 SQL 扫描。每个还原成员都对照已校验的长度和 SHA-256，零字节成员也一样。
**每次**启动后都要再做同样的长度和摘要核对，Vault 值与归档摘要也一样。

mega2 容器就是 Compose 的 `container_name`，并用 `compose ps` 确认。`compose up` 之前，
容器名、卷名和网络名都必须不存在，否则以 `TRIAL_NAME_COLLISION` 拒收且不启动任何东西。
启动之后，运行标签必须同时出现在被 inspect 的容器和被 inspect 的卷上。每次启动后，自有容器
必须处于运行状态。`State.Running` 必须是布尔值 `true`；字符串或畸形健康块以
`TRIAL_START_FAILED` 拒收。精确的试验卷必须挂载在 `/var/lib/mega2`。重绑定之后，先重启再做
第一次读回，第二次读回前再重启一次，并且**每次**启动后都从 SQL Catalog Oracle 重新读取重绑定
目录。安装器在重绑定前后读取归档中的每一个数据库。即使原语报告 `rebound: true`，目录未变化
也拒收。

重绑定和 `--mode verify-only` 使用 DEP-DL-07 参数 `--database-url-fd`、
`--target-server-address`、`--target-server-port`、`--expected-identity-json` 和 `--mode`。
试验库 URL 被复制进容器并以 `exec 3<` 打开，不会放到 argv。读回必须为归档点名的每一个数据库
提供带类型的 `oid`、`system_identifier`、`datname` 和 `has_mst2_physical_identity_binding`，
默认 `mega2,project` 集合中的 `project` 也一样。缺失的 `datname` 不会被补造，整数 `1` 不能当作
布尔值，意外的数据库键也会拒收。缺失数据库、`databases.mega2` 为空，或伪造的第二个数据库都会
拒收。试验 OID 可以不同于源 OID。SQL Catalog Oracle 的 `database_oid` 必须与重绑定 OID 相等，
函数定义必须把核心模式 OID 作为独立记号：`16384` 不能算进 `116384`。持久写回用同一套带类型
视图校验，并且必须等于第一次读回；能解析但内容不同的写回以 `IDENTITY_WRITEBACK_MISSING` 拒收。
只有这次持久读回和第二次启动一致后，`rollback_proven` 才为 true。

清理只删除本次运行拥有的资源。外来或无标签的容器或卷会留在原处，不会被 `compose down -v`
删掉。即使另一项资源是外来的，已核实身份的自有兄弟容器仍会被清除。`compose down -v` 必须
退出 0，并且自有试验容器、卷和网络都要得到明确的不存在证明。拆除过程中的传输失败仍会完成
其余清理；若仍有残留，以 `TRIAL_CLEANUP_FAILED` 报告。`SIGINT`、`SIGTERM` 与 `SIGHUP` 会
挂起到清理结束。最终现役检查期间记下的信号会在该检查之后收集，并在清理之后传播。现役摘要
默认在整个试验前后比较，调用方省略现役服务列表时也一样；状态不明的 inspect 一律失败关闭，
发生变化以 `TRIAL_LIVE_CHANGED` 拒收。第一次读回 OID 为 `16384`、第二次启动为 `99999` 时，
以 `IDENTITY_READBACK_DRIFT` 拒收，且不能算已证明。本卡不改动 DL-115 已开放的 CLI 门控。

**桩级范围。** 本卡验收谓词在 `GC-06` 契约桩上满足。除 `DEP-DL-07` 原语之外，证明还在试验
容器内执行 `volume-write`、`volume-read`、`vault write` 与 `vault read`。现有镜像并未定义
这些辅助命令。探针只检查五个重绑定标志；缺少辅助命令由后续还原或读回步骤报告，而不是更早的
`MEGA2_IDENTITY_REBIND_UNSUPPORTED` 拒收。

#### 备份归档界定与半成品删毁（DL-130）

正式导出的归档索引标定为 `bundle_kind="backup"`；演练归档为 `drill`，永不通过备份
界定检查（`BUNDLE_KIND_MISMATCH`）。归档为 `0600`，并以
`runtime/var-lib-mega2/` 前缀完整纳入 `/var/lib/mega2` 运行目录，每个成员均以 `0600`
存放。

尾检拒收导出时，半成品的 `.tar.gz` 会在错误抛出之前被删除，且父目录执行 fsync，
因此绝不向操作员交付半一致性归档。同一条失败路径还会按 `apply_order` 逆序归还外置
PostgreSQL 全前像。

本卡 `backup` CLI 入口保持关闭（`BACKUP_NOT_YET_ENABLED`）。

#### 物理标识、两阶段提交守卫与失败复原（DL-105）

备份从 PostgreSQL 系统目录采集非密钥的物理标识元数据并写入
`pg-physical-identity.json`：每个库的 `datname`、`oid`、`system_identifier`、
`mst2_metadata_namespace` 是否存在、`mst2_metadata_family_identity` 是否绑定，以及
文档级的 `has_mst2_physical_identity_binding` 标记。该文件为 `0600`。

预备的两阶段事务独立于连接存续，因此 `pg_prepared_xacts` 计数被检查两次——排空之后
一次，导出尾检再一次——语句为
`SELECT count(*) AS pending FROM pg_prepared_xacts WHERE database = ANY($managed_dbs)`。
计数非零即以 `EXTERNAL_PG_PREPARED_XACTS_PRESENT` 拒行。

备份异常复原依 `rollback-compose-<tx_id>.yml` 重建旧代容器，随后从围栏状态还原本机
重启策略。回滚组合钉住记录的镜像 ID，因此共享的 `:latest` 标签全程零修改：回滚文件中
一旦出现 `:latest`，在任何容器被触碰之前即报 `SHARED_LATEST_MUTATION`。

#### `was_running` 子集重起与 backup CLI 首次开放（DL-131）

备份异常复原只重启围栏快照记录为 `running == True` 的服务；取样时刻已停止的服务保持
停止。回滚绝不创建原先不存在的服务：组合重建只处理围栏状态中存在的服务。

本卡是唯一开放 `deploy-local.sh backup` 的卡。`backup --dry-run` 以
`BACKUP_DRY_RUN_PREFLIGHT` 作为标准输出首行的阶段标记（其后为 JSON 预检载荷），全程零
提交。已废弃的 `--keep-stopped` 参数一律以 `DEPRECATED_FLAG_REJECTED` 拒斥。

备份成功之后——以及被完整复原的失败之后——残留计数均为零：不留下
`backup-fence-state.json`、不留下 `rollback-compose-<tx_id>.yml`、不留下
`rollback_tag`。成功路径会把重启策略与 `was_running` 子集原样交还站点。

#### DEP-DL-07 重绑定与 `backup verify` 开放（DL-115）

`deploy-local.sh backup verify <archive>` 已开放。带物理绑定的归档在离线路径上仍输出
`ARCHIVE_INTEGRITY_ONLY`，且 `rollback_proven: false`。不带归档的 `backup verify` 以
`BACKUP_ARCHIVE_MISSING` 拒行。

带绑定归档的试还原：

```bash
./deploy-local.sh --non-interactive backup verify --trial-restore \
  --target-server-address <host:port> <archive>
```

`backup --trial-restore` 按同一条校验试还原处理，不会落到需要驱动的备份路径。
`backup verify --dry-run --trial-restore` 在创建任何试验资源之前即以
`TRIAL_DRY_RUN_FORBIDDEN` 拒行。

在创建试验卷或容器之前，先对目标试验镜像做离线探测：

```bash
docker run --rm --network none --entrypoint mega2 <image_id> \
  service rebind-storage-identity --help
```

探测要求退出码为 0，并且帮助文本包含 `--database-url-fd`、
`--target-server-address`、`--target-server-port`、`--expected-identity-json`
和 `--mode`。不查看宿主机 `PATH`。目标镜像缺少该原语即以
`MEGA2_IDENTITY_REBIND_UNSUPPORTED` 拒行。

重绑定只在隔离的 `dltest-trial-` 容器内执行，使用上述同一组参数、分开的主机和端口，
以及 `--mode rebind`。试验栈先还原目录状态，再读取 SQL Catalog Oracle：
`to_regclass('mst2_metadata_namespace')`、`pg_database.oid`、`pg_namespace.oid`
以及 `pg_get_functiondef('mst2_route_scope_valid(text)'::regprocedure)`。
目录失同步、重绑定后目录未变化或目录陈旧，都以 `PG_IDENTITY_METADATA_MISMATCH`
拒行。原语退出码 22 同样是该失配。退出码 23 是 `REBIND_PRECONDITION_FAILED`。
现役卷不会被挂载。命令退出后，试验栈以及内部创建的 `dltest-trial-root-*`
目录都会被清掉。调用方提供的工作目录会保留。

校验、试还原和重绑定命令在执行前检查目录写入，包括多余空格、制表符和
`pg_restore --clean`。Vault 标记正文不会被当成命令。命中即以
`IDENTITY_SQL_BYPASS_FORBIDDEN` 拒行。

校验器只消费一次已校验的归档快照，并从中读取 `pg-physical-identity.json`。
`datname` 必须与数据库键一致，数据库成员和写入归档时记录的源 OID 必须与该证据一致。
伪造以 `PG_IDENTITY_METADATA_MISMATCH` 拒行。若身份成员存在但
`manifest.extra.pg_identity_*` 不完整，离线校验返回有限的遗留结论
`ARCHIVE_INTEGRITY_LEGACY`，不会把该归档当成无绑定归档。之后的试验目标在还原后可以
出现不同的 OID，这种偏移不算归档伪造。DL-115 不把 `rollback_proven` 设为 true。
两次连启的 OID 扰动证明属于 DL-132。

`scripts/tests/test_backup_isolated_export_and_cli.py` 中的
`test_dl67_backup_verify_entry_stays_closed` 不在 DL-115 写集内，本卡不改该文件。

#### 还原准入与尚未开放的 `restore` 入口（DL-20）

本快照中 `deploy-local.sh restore` 仍处于门控状态。公开 CLI 会先解析路由：未知参数以 `UNKNOWN_ARGUMENT` 拒行；未带 `--confirm-destroy` 的裸 `restore` 以 `CONFIRM_DESTROY_REQUIRED` 与退出码 2 拒行；归档操作数不是已注册的公开 restore 参数，以 `UNKNOWN_SUBCOMMAND` 拒行；`restore --confirm-destroy` 以 `RESTORE_NOT_YET_ENABLED` 与退出码 78 拒行。`--non-interactive` 只在子命令之前有效。`--provenance-only` 与 `--target-server-address` 是辅助入口 `restore_cli` 的选项，不是公开 restore 开关。辅助入口 `restore_cli` 在关闭时仍以 `RESTORE_NOT_YET_ENABLED` 拒行。该入口只在完成切代协议的卡中开放。

门控之后的还原准入遵循规范顺序，且全程只读：

1. **写权准入（1）。** 首调 `inspect_local_write_authority(manifest, "restore", read_only=True)`。期望项目来自独立的目标配置（`project`、`secrets/<project>` 权威根，或默认 `mega2`），绝不取自清单文档自身。处于禁写 `challenge_state` 时以 `AUTHORITY_STATE_BLOCKED` 拒行，父目录 `sync` 未完成时以 `MANIFEST_DIR_SYNC_REQUIRED` 拒行，项目不符时以 `AUTHORITY_CONFLICT` 拒行，清单损坏或版本不受支持时以 `MANIFEST_CORRUPT` 拒行。该检查不触碰宿主机、归档或外部实例上的任何内容。
2. **归档准入（2）。** 只打开一个 `O_NOFOLLOW` 描述符，核验 `0600`，在同一描述符上扫描并哈希，并在交出结果前复核 inode、大小与 mtime。成员名必须已是规范形式，成员模式必须与内嵌索引一致，`manifest.json` 与 `provenance/.mega2-authority.json` 上限均为 4 MiB；正式还原遇到 `drill` 或缺失的 `bundle_kind` 时以 `BUNDLE_KIND_MISMATCH` 拒行。绝对路径、`..` 穿越、链接、重名、声明大小超出可用空间、流式大小与声明不符、累计流式字节超出可用空间，以及列出成员的 SHA-256 与内嵌索引不符，均以 `RESTORE_ARCHIVE_UNSAFE` 拒行。归档缺失时以 `RESTORE_ARCHIVE_MISSING` 拒行。声明大小与累计流式字节都能被可用空间容纳时，大于 32 MiB 的合法成员可以通过。无关的 `provenance/*` 成员在流式哈希后丢弃，只保留权威文档。
3. **强确认（3）。** 准入必须显式给出 `existing_data` 或非空且可用的目标根路径，绝不默认目标为空。空列表或全为 `None` 的根路径会被拒绝。两项同时给出时取并集，因此 `existing_data=True` 不会被丢弃。目标已有数据时，还原要求字面量 `--confirm-destroy`（`confirm_destroy is True`）。仅给 `--yes`（或 `--non-interactive`）绝不足够：调用在碰盘前以 `RESTORE_CONFIRM_DESTROY_REQUIRED` 非零退出。

**`provenance-only` 溯源读取。** 归档内嵌清单只作为溯源读取：`classification="provenance-only"` 且 `adopted=False`。其中的任何内容都不会被复活——不含开关、钩子、路径或权威锚点——因此归档永不可能复活已退役配置或覆盖现役部署清单。内嵌 `deployment_id` 或 `generation` 与现役清单冲突时只报告冲突，仍不采纳。溯源成员位于归档内 `provenance/` 下并保持只读。`peak_buffer` 同时计入读块以及保留的权威文档或索引字节。

**外置 PostgreSQL 预检。** 在碰盘之前，还原在外部实例上核验四项能力。管理角色须具备 `CREATEROLE`（`EXTERNAL_PG_NO_CREATEROLE`）与 `pg_signal_backend`（`EXTERNAL_PG_NO_SIGNAL_BACKEND`），且能力列必须是布尔值 `True`。指向维护库的控制直连必须成功（`EXTERNAL_PG_CONTROL_UNREACHABLE`），即使普通查询会话仍能应答。受管角色被项目外共享时以 `EXTERNAL_PG_SHARED_ROLE` 拒行。受管角色在受管库之外持有会话时以 `EXTERNAL_PG_ROLE_SESSION_OUTSIDE` 拒行。无关库 `B` 为必填：它必须位于受管集合与维护库之外，出现在目录中，并能建立真实的只读连接，且布尔探测（`SELECT TRUE AS ok`）确认所连数据库与只读状态（`EXTERNAL_PG_UNRELATED_DB_ISOLATION`）。缺少 `query`、探测行不是布尔值，或连接被路由到其它库时，均以同一错误码拒行。受管库列表包含维护库时以 `EXTERNAL_PG_MAINTENANCE_SCOPE` 拒行。

#### 原始 tar 头遍历（DL-133）

恢复只打开一个 `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` 描述符。头遍历对它的 `os.dup` 使用 `gzip.GzipFile`，并在 `tarfile` 读取前把偏移拨回 0；不会对路径调用 `gzip.open`。PAX `size` 与 GNU base-256 才是有效大小，因此超过 8 GiB 的合法成员在空间足够时被接受，伪造的 `size=0` 也不能藏起超过 1 MiB 的头体。`zlib.error` 记为 `RESTORE_ARCHIVE_UNSAFE`。PAX 路径中的 NUL 被拒绝。写入与校验拒绝 casefold/NFC 名称冲突。反斜杠路径这类非冲突的非规范名由恢复预检拒绝；这并不表示每一次恢复拒绝都会在写入时拒绝。

#### 恢复围栏、回滚钉扎与排空（DL-89）

排空执行 `REVOKE CONNECT ON DATABASE <db> FROM PUBLIC, <managed_roles>`，随后对每个受管角色/受管库读取 `has_database_privilege(role, db, 'CONNECT')` 并要求 `False`。围栏前像记录每个角色的 CONNECT 授权，供后续归还。零写者普查统计 `$managed_dbs` 上所有非安装器 `pg_stat_activity` 后端，不只 client backend；畸形 PID 行拒绝。`rollback-compose-<tx_id>.yml` 含 `pull_policy: never` 与 `network_mode: none`。回滚打标按 Docker 目标与命名空间串行，即使未提供权威根。备份发布不遗留 `.publish.lock`。公开 `restore <archive>` 返回 `UNKNOWN_SUBCOMMAND`；只有 `restore --confirm-destroy` 以退出码 78 返回 `RESTORE_NOT_YET_ENABLED`。`dl_restore` 对转发参数返回关闭的恢复门码。

#### 按容器 ID 钉死的停服围栏（DL-134）

`REVOKE CONNECT` 之后，排空用持久化的完整容器 ID 执行 `update --restart=no`、`stop` 与 `inspect`。inspect 结果必须恰好是一个对象，且 ID 与服务名都吻合；重命名或替换容器是 `RESTORE_CONTAINER_MISMATCH`。畸形 inspect 输出是 `RESTORE_BARRIER_EVIDENCE`。`running=false`、`status=exited`、`restart=no` 分别独立要求；任一服务未停稳即以 `RESTORE_BARRIER_OPEN` 拒行，之后不会调用 `pg_terminate_backend`。

#### promotable 暂存与中止复原（DL-121）

暂存先原子占用新的 `promotable/` 目录，并在解包前核对已准入归档的 SHA-256。载荷保留所有者写位；源 `.mega2-authority.json` 只读隔离且不被采用。中止按逆 `apply_order` 归还持久化的 PG 前像，并以 `pull_policy: never` 用本地回滚标签重建。复原保留挂载、只读标志、宿主 IP/UDP 端口、环境、用户、健康检查与别名，只替换镜像。已停止的服务用 `--no-start` 重建。替换归档或容器均拒绝。公开 `restore <archive>` 返回 `UNKNOWN_SUBCOMMAND`；`restore --confirm-destroy` 以退出码 78 返回 `RESTORE_NOT_YET_ENABLED`。

#### 演练克隆与切代复原（DL-47）

`verify-clone` 使用暂存载荷的一次性副本、唯一的 `internal: true` 网络、固定镜像 ID，且不运行通知 worker。Mega2 在 `0.0.0.0:9000` 监听并配置数据库、Redis、S3 与基础目录；就绪等待 HTTP 健康，而不只是进程运行。核心探针在克隆目标上使用 `/api/v1/status`、OpenAPI、制品发现与 Git 能力。克隆在探针之前、探针之后以及拆除期间各读取一次可提升库上的 `cl_webhook_outbox`。这些行必须保持一致；行被改动时以 `CLONE_OUTBOX_MUTATED` 拒行，拆除时无法再次读取证据则以 `CLONE_OUTBOX_UNCHECKED` 拒行。克隆失败时只删除本次创建的数据与 Compose 文件，同一 token 在清理完成后可以重试。既有克隆数据保持不动。清理跟踪本次拥有的数据与 Compose 文件，保留既有数据，拆除前核验引擎级所有权。切代复原先按逆 `apply_order` 归还 PG 前像，再处理 Docker 标签与重建；维护库 ACL 不触碰。随后按记录的本地镜像 ID 就地补回缺失的专有回滚标签。固定文件是 `rollback-compose-<tx_id>.yml`。共享 `:latest` 标签不会被改写、删除或重新指向。

#### 旧镜像预检与缺像复原（DL-135）

切代前，每个记录的 `sha256` 镜像 ID 必须在本地存在且与 inspect 结果一致。缺失或不匹配的镜像以 `ROLLBACK_IMAGE_MISSING` 拒行；不确定的 inspect 不等于缺失。记录的 ID 若不是固定的 `sha256` 摘要，包括共享名 `mega2:latest`，则以 `SHARED_LATEST_MUTATION` 拒行，切代动作不会开始。预检在复原边界内执行，因此包装器按逆 `apply_order` 归还记录的 PG 前像，并且不启动该动作。预检本身不执行 Compose。

复原会独立于第一次 inspect 再次核对记录的镜像。若第一次 inspect 报告镜像缺失，而随后的复原 inspect 找到了记录的本地 ID，`repair_restore_rollback_tags` 会用该 ID 补回缺失的专有标签，并且不改动共享 `:latest`。重建使用 `rollback-compose-<tx_id>.yml`。若镜像仍然不可用，复原以 `ROLLBACK_IMAGE_MISSING` 拒行并跳过 Compose；操作员恢复镜像前，旧服务保持停止。复原失败时保留已持久化的围栏，便于镜像恢复后重试。公开的 `restore --confirm-destroy` 在 DL-136 之前保持 `RESTORE_NOT_YET_ENABLED`。

#### `DEP-DL-07` 物理标识重绑定与 `restart_policy` / `was_running` 子集（DL-106）

**冻结探针与重绑定。** 归档携带物理标识绑定时，还原只对不可变的 `sha256` 镜像 id 执行 `docker run --rm --network none --entrypoint mega2 <image_id> service rebind-storage-identity --help`。帮助文本必须退出 0，并同时包含精确选项 token `--database-url-fd`、`--target-server-address`、`--target-server-port`、`--expected-identity-json` 与 `--mode`；浮动镜像、残缺选项名或不完整探针都在任何改动之前以 `MEGA2_IDENTITY_REBIND_UNSUPPORTED` 拒行。只有该探针离线。选定的宿主描述符（默认 fd 3）会在改写命令之前被完整读取。描述符缺失、关闭或为空时以 `IDENTITY_REBIND_FAILED` 拒行，且不启动重绑定容器。runner 通过显式 `input` 通道接收该载荷。随后重绑定使用 `-i` 在指定目标网络（默认 host 网络）执行，容器以 `--database-url-fd 0` 从 stdin 读取 DSN。DSN 不会出现在 argv 或错误文本中。退出码 22 为 `PG_IDENTITY_METADATA_MISMATCH`，23 为 `REBIND_PRECONDITION_FAILED`。`restore` 之前的 `--non-interactive` 仍到达关闭门控。

**源身份与目标读回。** `read_archive_identity` 只接受唯一的规范 `pg-physical-identity.json`，核对其摘要与已准入索引一致，并拒绝聚合绑定标志与逐库标志不一致的文档。身份标志必须是 JSON 布尔值；整数 `1` 不等于 `true`。归档与源证据必须具有完全相同的逐库集合，并逐字段一致。重绑定之后，SQL Catalog Oracle 读取 `current_database()`、实时数据库/模式 OID、路由函数体，以及 `mst2_metadata_namespace` 的持久化行（`database_oid`、`core_schema_oid`、`metadata_schema_oid`、`server_address`、`server_port`）。只有 `to_regclass` 找到 `mst2_metadata_family_identity` 时才查询 family 表，并且只比较真实列 `core_schema_oid` 与 `metadata_schema_oid`。`family_required: false` 会跳过该表。多余绑定行不会被 `LIMIT 1` 隐藏。PostgreSQL 的 `inet::text` 值（例如 `127.0.0.1/32`）与裸目标地址视为相等。期望值绑定到实际目标端点。每个绑定数据库在两次目标启动之后，都通过新的按库客户端读回。陈旧目录、OID 扰动、地址或端口错误、绑定缺失，或客户端仍连在其它库上，均以 `SQL_CATALOG_ORACLE_MISMATCH` 拒行。`prepare_restore_before_clone` 在 `verify-clone` 之前完成全部重绑定与读回；检查失败时不启动任何 clone 容器。

**禁止手写目录 SQL。** 还原路径上的每次 query 与 execute 都经过 SQL 守卫。守卫是本模块目录 `SELECT` 语句加上精确 `GRANT`/`REVOKE CONNECT` 的允许名单。语句分隔符、SQL 注释、`SELECT INTO`、带副作用的 `SELECT` 函数，以及 `UPDATE`、`INSERT`、`DELETE`、`ALTER`、`DROP`、`CREATE`、`MERGE`、`COPY` 或 `TRUNCATE` 均以 `IDENTITY_SQL_BYPASS_FORBIDDEN` 拒行。

**分步回滚。** 围栏在 11 字段快照之外保存每个服务的 `max_retry_count`。围栏 `running` 与现场 inspect 的 `Running` 必须在第一次 Docker 改动之前就是真正的布尔值。固定回滚重建使用 `compose up --no-start --force-recreate --pull never`，重建本身不启动任何服务。随后每个现存服务先恢复记录的 `restart_policy`（包括 `on-failure:<max_retry_count>`），再进入启动阶段；只有 `was_running == True` 的服务会被启动。原先未运行的服务若因既有状态仍在运行则停回，最终 inspect 核验策略、重试上限与运行状态。缺失服务永不被创建；除明确的 container-not-found 证据外，任何 inspect 错误都拒行而不推断缺失。`was_running == True` 未启动次数、非运行服务被启动次数与缺失服务被创建次数之和为 `0`。公开的 `restore` 入口在 DL-136 之前仍以 `RESTORE_NOT_YET_ENABLED` 关闭。

#### DEP-DL-07 重绑定与 `backup verify` 首次开放（DL-115）

消费带物理绑定归档的试还原，通过受审原语
`mega2 service rebind-storage-identity --target-server-address <address>` 完成
`DEP-DL-07` 重签绑定。在 `GC-06` stub 与 `SQL Catalog Oracle` 两种目标上，缺少该原语
的目标立即以 `MEGA2_IDENTITY_REBIND_UNSUPPORTED` 报错，不提供任何回退。

零绕过原则：`backup verify` 的任何路径都不得用拼接 SQL 改写元数据目录。任何会针对目录
发出 `UPDATE`、`INSERT`、`DELETE`、`ALTER TABLE`、`DROP TRIGGER`、`TRUNCATE` 或
`psql` 的命令均以 `IDENTITY_SQL_BYPASS_FORBIDDEN` 拒行。伪造的
`pg-physical-identity.json` 以 `PG_IDENTITY_METADATA_MISMATCH` 拒行，缺失归档以
`BACKUP_ARCHIVE_MISSING` 拒行。

本卡是唯一开放 `deploy-local.sh backup verify` 的卡；离线校验处理器接入该入口，并输出
分级结论与 `rollback_proven` 判定。

#### 恶意归档成员以 `RESTORE_ARCHIVE_UNSAFE` 拒行（DL-133）

还原准入拒绝五类恶意成员，且所有拒绝共用同一机器错误码 `RESTORE_ARCHIVE_UNSAFE`，并在消息中点名违规成员：

- **绝对路径与 `..` 穿越。** 成员名以 `/`（或盘符前缀）开头、或含有 `..` 路径分段的，在解包前即拒行。归档文件本身也不允许是符号链接。尚未规范化的名字——空分段、`.` 分段、前导 `./`、末尾 `/` 或反斜杠——在重名检查之前即拒行。
- **越出归档根的链接。** 还原归档不携带任何符号链接或硬链接成员：凡链接成员一律拒行，绝不做解析。
- **重名成员。** 重名检查以 `unicodedata.normalize("NFC", name).casefold()` 为键，因此 `Data.bin` 与 `data.bin`、或 NFC 与 NFD 两种写法不能同时准入。后一个成员永不能悄悄覆盖前一个。
- **压缩炸弹。** 每个成员按流读取，且流式字节数必须与声明大小一致。声明大小或流式大小超过归档所在文件系统可用空间时，在流式读取过程中拒行。合法成员——包括大于 32 MiB 的成员或全零转储——只要该大小能被可用空间容纳即可准入。仅凭展开率不构成拒行。
- **SHA-256 篡改。** 每个列出的载荷成员与溯源成员在流式读取时重算摘要，并与内嵌的 `manifest.json` 索引比对。`manifest.json` 本身就是该索引：离线预检不会用外部摘要认证这份索引。列出成员的任一字节被翻转即以 `RESTORE_ARCHIVE_UNSAFE` 拒行。

`refused_acceptance()` 统计被预检放行的恶意探针，干净的拒绝合计为 `0`；它不读取每类计数。`unsafe_acceptance()` 统计被放行的归档，因此干净归档贡献 `1`，每个恶意探针贡献 `0`。`archive_safety()` 对干净归档返回 `ok=True` 与 `refused=None`，并且不会吞掉 `ARCHIVE_MODE_UNSAFE` 这类非 `RESTORE_ARCHIVE_UNSAFE` 拒绝。类名来自 `UNSAFE_MEMBER_CLASSES`。

#### 还原围栏状态、固定回滚组合与统一排空（DL-89）

**`restore-fence-state.json`。** 围栏只在完整的只读准入之后写入：`ok` 为 `True`，`committed` 为 `False`，`writes` 为空，`authority.allowed` 为 `True`，且归档报告带有 SHA-256。任一条件缺失都以 `RESTORE_ADMISSION_INCOMPLETE` 拒行，并且不落盘。文档为 `0600`，位于 `0700` 项目目录内，携带每个已知服务的 11 字段快照（`name`、`id`、`image`、`image_id`、`state`、`status`、`running`、`restart_policy`、`restart_count`、`exit_code`、`started_at`）、`absent_services` 与 `external_pg_lock_state`。发布时先用唯一的 `O_CREAT|O_EXCL|O_NOFOLLOW` 暂存文件，`fsync` 后再以不替换的方式链接到位。并发的第二次打开保留首次字节。重入会校验已存文档的 schema（`RESTORE_FENCE_STATE_SCHEMA`），并返回 `written=False, reused=True`，不再带有 `unchanged` 标记。

**回滚标签与 `rollback-compose-<tx_id>.yml`。** 在任何容器停止之前，每个现存服务都打上 `mega2-rollback-restore/<project>/<service>:<tx_id>`。标签绑定围栏的 `tx_id`。已有标签仅在它仍指向记录的 `image_id` 时复用；指向其它镜像时以 `ROLLBACK_TAG_FAILED` 拒行，并保留首次标签。`render_restore_rollback_compose` 拒绝没有已记录标签的服务。组合文件原子写出（`0600`）并引用这些标签。共享 `:latest` 标签全程既不读取也不改写（`SHARED_LATEST_MUTATION`）。`absent_services` 中的服务永不被创建。

**统一外置 PostgreSQL 排空。** `drain_old_generation` 在首次变更之前要求：已落盘围栏的 `tx_id` 一致，每个现存服务都有已记录的回滚标签，且 `rollback-compose-<tx_id>.yml` 与这些标签一致（`ROLLBACK_TAG_FAILED` / `ROLLBACK_COMPOSE_MISSING`）。受管库名、维护库与无关库 `B` 先做检查：仅大小写不同的碰撞（如 `Project` 与 `project`）以 `EXTERNAL_PG_SCOPE_AMBIGUOUS` 拒行，`B` 落在受管集合内以 `EXTERNAL_PG_UNRELATED_DB_TOUCHED` 拒行，两者都不执行 `REVOKE`。计划中的 `REVOKE CONNECT` 语句先对照 `B` 检查，且 `B` 必须能建立真实的只读连接，然后才执行第一条 `REVOKE`。排空复用围栏中已保存的 `external_pg_lock_state` 前像，不会在 `REVOKE` 之后重新采集 ACL。顺序为 `REVOKE CONNECT`，随后对每个现存服务执行 `docker update --restart=no` -> `stop` -> 三字段 `inspect`，随后执行单条作用域内 `pg_terminate_backend`，随后校验 `pg_prepared_xacts == 0`，最后校验剩余后端归零。停服屏障仍打开时，在 `pg_terminate_backend` 之前以 `RESTORE_BARRIER_OPEN` 拒行。停服与踢除步骤的后续验收由 DL-134 负责；本卡仍会拒绝打开的屏障。两阶段提交证据必须恰好是一行非空计数；缺失或空值以 `EXTERNAL_PG_PREPARED_XACTS_PRESENT` 拒行。剩余后端的列举不按角色名排除。只有安装器查询证明过的 PID 才会被排除；因为终止是异步的，零写者检查会在有界时间内重试。仍有后端时以 `RESTORE_WRITERS_PRESENT` 拒行。

**无关库 `B` 保持健康。** 目录中可见不等于服务健康。`B` 必须出现在 `pg_database` 中，并且独立客户端能在每个排空阶段读取并执行可逆写入。目录行存在但客户端连接失败时，在任何 `REVOKE` 之前以 `EXTERNAL_PG_UNRELATED_DB_ISOLATION` 拒行。任何排空语句都不得点名 `B`，维护库 ACL 全程不被触碰。

#### 仍未开放的 `restore` 入口、受管服务停止与作用域内踢除（DL-134）

**CLI 入口保持关闭。** 公开的 `deploy-local.sh restore` 路由会先解析参数。既无归档也无 `--confirm-destroy` 的裸 `restore` 以 `CONFIRM_DESTROY_REQUIRED` 与退出码 2 拒行。带归档或 `--confirm-destroy` 的 `restore` 在 DL-136 开放之前以 `RESTORE_NOT_YET_ENABLED` 与退出码 78 拒行。未知参数以 `UNKNOWN_ARGUMENT` 拒行。内部辅助入口 `restore_cli` 在关闭时以 `RESTORE_NOT_YET_ENABLED` 与退出码 2 拒行；该辅助结果不是公开 shell 的退出码。`RESTORE_CLI_OPEN` 保持为假，解锁卡仍是 DL-136。

**旧代服务停止。** 在核验已落盘围栏、回滚标签与 `rollback-compose-<tx_id>.yml` 之后，排空对围栏快照中每个现存服务依次执行 `docker update --restart=no`、`docker stop`、`docker inspect`。只有 `existed == True` 的服务会被停止；缺失服务永不创建、也不停止。停止发生在 `REVOKE CONNECT` 之后、作用域内踢除之前。

**作用域内踢除。** 容器停稳且停服屏障关闭后，以单条语句踢除残留会话：`SELECT pid, pg_terminate_backend(pid) ... WHERE datname = ANY($managed_dbs) AND pid <> pg_backend_pid() AND usename = ANY($managed_roles)`。库谓词、角色谓词与排除自身这三项都必须保留。仅按库过滤会纳入受管库中的无关角色。`IN (...)` 不是接受的写法，反向的 `datname <> ALL(...)` 作用域也会被拒行。每一结果行携带后端 PID 与布尔信号结果。报告列出信号返回真的 PID。信号为假时以 `RESTORE_TERMINATE_FAILED` 拒行；缺少整数 PID 的行以 `RESTORE_TERMINATE_EVIDENCE` 拒行。

**三字段屏障。** 停止之后，每个 `existed == True` 服务必须报告布尔值 `running == false`、`restart_policy == "no"` 与 `status == "exited"`。`barrier_failure_count()` 统计每个 `existed == True` 且三字段 inspect 未全部关闭的服务，其中包括缺少 `restart=no` 的服务。顺利路径之和为 0。缺失或非布尔的 `Running` 以 `RESTORE_BARRIER_EVIDENCE` 拒行，不会被当成已停止。任何非零计数都在 `pg_terminate_backend` 之前以 `RESTORE_BARRIER_OPEN` 拒行，还原不会继续进入后续暂存。围栏中的 `external_pg_lock_state` 前像保持排空前记录的内容；停止与踢除不会重新采集它。无关库 `B` 在停止与踢除期间仍由独立客户端读取并执行可逆写入。

#### `promotable` 暂存隔离与暂存中止复原（DL-121）

**暂存至 `promotable`。** 还原仅在归档准入预检通过之后，才把归档载荷解包入 `promotable` 暂存区（`/var/lib/mega2` 成员落在 `promotable/var-lib-mega2`）。暂存文件保留记录的 POSIX 权限位并补回属主写位（下限 `0600`），使暂存数据目录对新代保持可写；暂存根以 `0700` 创建。

**归档源锚点隔离。** 归档源 `.mega2-authority.json`（以及 `provenance/` 下所有成员）绝不写入宿主权威锚点，而是以只读（`0400`）隔离在 `promotable/.quarantine/` 内，并标记 `classification="provenance-only"`、`adopted=False`。暂存前后会比对宿主锚点字节，发生改动即 `HOST_AUTHORITY_MUTATED` 拒行。

**暂存中止。** 暂存阶段任一失败（含解包或 `fsync` 错误）都只按已落盘的 `restore-fence-state.json` 所记逆 `apply_order` 归还外置 PG 权限前像。调用方覆盖围栏或 `apply_order` 会被拒绝；缺少 CONNECT 前像时拒行，而不会默认改成 `REVOKE`。随后核对停前固定的 `rollback-compose-<tx_id>.yml` 是否覆盖每一个现存服务及其本地回滚标签，并核对该标签的镜像 id 与围栏记录一致，再按检查到的旧服务定义重建，仅把镜像固定为该回滚标签（`--pull never`、`--force-recreate`）。重建后恢复并复查重启策略与记录的运行状态。共享浮动 `:latest` 标签全程不被触碰：以 `:latest` 结尾的标签或组合行以 `SHARED_LATEST_MUTATION` 拒行，本地回滚镜像缺失或不匹配以 `ROLLBACK_IMAGE_MISSING` 拒行，回滚文件不完整以 `ROLLBACK_COMPOSE_DRIFT` 拒行，记录为缺失的服务永不被创建。失败暂存残留会移到 `promotable-failed-<tx_id>`，避免重试混入上一代文件。本卡中 `restore` CLI 入口仍以 `RESTORE_NOT_YET_ENABLED` 保持关闭。

#### `verify-clone` 隔离验活与切代前失败复原（DL-47）

**独享 `verify-clone`。** 切代之前，还原为已暂存的 `promotable` 栈启动一份独享克隆。克隆先占用本次运行的所有权记录，使用独有的 Compose 项目与独有的 `internal: true` 网络，并拒绝冲突的并发运行。每个服务都固定到记录的 `sha256` 镜像 id；裸仓库名或浮动 `:latest` 以 `CLONE_IMAGE_NOT_FIXED` 拒行。克隆只挂载暂存数据的一次性副本，绝不挂载现役目录。通知通过 mega2 的真实开关 `MEGA_NOTIFICATION__ENABLED=false` 关闭。`internal: true` 去掉出网路径，克隆发不出通知。

**核心只读探针。** 就绪检查与 `up` 使用同一份私有组合文件（`compose -f ... ps`），并对仍在启动的服务做有界重试。每个服务报告运行中之后，克隆运行 DL-16 核心只读探针：`http.health`、`http.openapi`、`api.repos` 与 `git.capabilities`。探针目标由克隆导出，并发布在仅属于该克隆的宿主端口上。缺少目标、现役默认地址 `http://127.0.0.1:9000`、空探针列表或缺少传输层时一律拒行，不会谎报克隆健康。全部探针只使用 `GET`/`HEAD`/`OPTIONS`。

**`cl_webhook_outbox` 保持零变更。** 克隆要求提供 `promotable` 库的 outbox 观察者。观察者在探测前、探测后以及拆除过程中读取 `id`、`state`、`lease_epoch`、`attempt_count` 与 `updated_at`。`pg=None` 以 `CLONE_OUTBOX_UNCHECKED` 拒行。任一字段变化以 `CLONE_OUTBOX_MUTATED` 拒行。由于服务启动会拉起 outbox 工作进程，克隆只针对一次性副本运行，从而使 `promotable` 行保持不变。

**失败即清理临时克隆。** 组合文件从首次写出到拆除全程受保护，包括 outbox 首次读取失败。无论发生什么——启动失败、就绪超时、探针失败或 outbox 被改写——都会先核验所有者，再移除临时克隆（`compose -f ... down -v --remove-orphans`）。`down` 失败时保留组合文件与所有权记录以便重试，并以 `CLONE_CLEANUP_FAILED` 拒行。成功必须确认 `temp_stack_removed`。

**切代前失败复原。** 切代失败时，复原读取已落盘的 `restore-fence-state.json`，拒绝事务或维护库覆盖，并要求每一份 CONNECT 前像齐全。随后核验停前的 `rollback-compose-<tx_id>.yml`，在专有回滚标签缺失时用记录的镜像 id 就地补标，严格按逆 `apply_order` 归还外置 PG 封锁前像，再按检查到的旧服务定义重建，仅把镜像固定为该回滚标签（`--pull never`、`--force-recreate`）。重建失败也不能跳过前像归还。共享浮动 `:latest` 标签全程既不读取也不改写（`SHARED_LATEST_MUTATION`），维护库 ACL 全程不被触碰。留给 DL-135 的缺镜像拒绝码不是本卡的单独契约；复原复用既有重建检查。内部包装 `run_cutover_with_recovery` 在切代动作失败时执行该复原。公开的 `restore` 入口保持关闭：裸 `restore` 仍返回 `CONFIRM_DESTROY_REQUIRED`，带归档或 `--confirm-destroy` 的 `restore` 在 DL-136 之前仍返回 `RESTORE_NOT_YET_ENABLED`，见上一节关闭入口说明。

#### 切代前的 `ROLLBACK_IMAGE_MISSING`（DL-135）

切代开始之前，旧代的每个本地记录 `image_id` 都在本地引擎中 inspect（`cutover_image_precheck`）。引擎已不再持有的记录镜像，或 inspect 结果与围栏记录不一致时，以 `ROLLBACK_IMAGE_MISSING` 拒行并点名该服务与缺失镜像，切代绝不启动。

同一错误码同样守护切代前失败复原：重建所需的镜像缺失时，`cutover_failure_recovery` 先归还外置 PG 前像，再在任何 compose 调用之前以 `ROLLBACK_IMAGE_MISSING` 拒行。未固定为 `sha256` 的记录 `image_id` 更早以 `SHARED_LATEST_MUTATION` 拒行，确保共享浮动标签永不被当作回滚来源。DL-47 的 `verify-clone` 隔离、outbox 证据与清理规则继续有效。公开的 `restore` 入口保持关闭：裸 `restore` 仍返回 `CONFIRM_DESTROY_REQUIRED`，带归档或 `--confirm-destroy` 的 `restore` 在 DL-136 之前仍返回 `RESTORE_NOT_YET_ENABLED`。

#### `sync_manifest_durable` 增代、重签、`dir-sync` 前滚与 pin 稳态（DL-76）

**经验证的耐久增代。** `verify-clone` 完整全绿之后，`commit_restore_cutover` 用同一把锁覆盖清单提交与激活动作。它读取已落盘围栏，要求事务、Compose 服务集合、成功探针、outbox 零变化、临时栈已拆除及终态镜像表一致，并在写进度前验证完整候选。项目、部署、authority root、挑战状态与授权均取自磁盘清单；外来候选在任何改动之前拒行。代际经 `sync_manifest_durable` 恰好增加一次，`authority_tx_id` 绝不回退。

**重启恢复与原子重签。** 进度记录保存完整候选文档、事务、目标代际与镜像表。若 `os.replace` 已成功而父目录 `sync` 失败，同一事务先完成挂起同步，再从记录的候选或已提交的磁盘代际继续；即使重新加载清单也不会锁死切代或重复增代。目标 `.mega2-authority.json` 按已提交清单原始字节原子重签，且不会改变数据目录权限。已完成事务的重试只读，绝不会撤销后续 re-pin。

**清理与 pin 稳态。** 容器名经 `com.docker.compose.service` 映射为 Compose 服务，故只重设 `mega2-active/<project>/<service>:current`，共享 `:latest` 永不被触碰。清单保留全部既有 pin 服务，并记录 `image_id`、`digest`、`digest_ref`、`repo_digests` 与 `current_tag`。既有渲染器写出 `0600` 的 `pinned-images-override.yml`，使用这些专有标签与 `pull_policy: never`，并在适用时保留 `website-db-init` 绕过项。旧代 authority 残留只在重签、打标与覆盖文件完成后删除，随后同步目标目录；同步失败可重试。`restore` CLI 保持关闭，唯一首次开放卡是 DL-136。

#### 公开 `restore --confirm-destroy`、正式地址终态重绑定与围栏退役（DL-136）

**首次公开开放与归档权威。** DL-136 通过真正的应用分发器开放 `restore --confirm-destroy`。缺失归档返回 `RESTORE_ARCHIVE_MISSING` 与退出码 2。裸 `restore` 仍返回 `CONFIRM_DESTROY_REQUIRED`。已确认归档、确认标志及 `--target-server-address` 绑定到执行过程，冲突的驱动值在任何改动之前拒行。已准入归档的摘要与身份会贯穿暂存；随后路径被替换时以 `ARCHIVE_IDENTITY_CHANGED` 拒行。已准入归档内的 `pg-physical-identity.json` 始终为权威；不一致的调用方文档拒行。绑定归档在打标、建围栏、REVOKE 或停流之前，必须具备正式生产地址与端口并成功通过冻结 DEP-DL-07 帮助探针。

**驱动。** 单元测试注入 docker、PostgreSQL、runner、plan 与 transport 驱动。公开分发器仅在 `MEGA2_AUTHORITY_ROOT` 或 `MEGA2_DEPLOY_DIR` 含有 `deployment-manifest.json`，且已设置 `MEGA2_PG_HOST`、`MEGA2_PG_PORT` 与 `MEGA2_PG_USER` 时加载现场 docker 与 PostgreSQL 驱动。否则已存在的归档返回 `RESTORE_DRIVERS_REQUIRED`。隔离单元套件不对真实宿主执行成功的公开还原。归档中的 `<database>.sql` 由调用方提供的 `start_target` 回调加载；`run_restore` 自身不加载这些转储。

**停流、clone 与生产边界。** `drain_old_generation` 位于复原边界之内。首次改动之后的停流失败会归还 CONNECT 前像；若停止屏障已关闭，则重建旧代；若屏障阻止安全重启，则在归还 CONNECT 后保持服务停止并给出明确错误。clone 地址重绑定、两次目标启动与新鲜目录读回先于 `verify-clone`。随后正式地址生产重绑定会在任何生产启动之前，按每个绑定数据库自己的 OID 与正式端点逐库核验。停流后 clone 失败时，复原先重绑回正式地址并读回，再启动旧容器；若该重绑定失败，服务保持停止。

**日志化载荷提升与前滚。** 载荷提升在第一次 rename 之前写入 `.restore-payload-progress.json`，并同步两个受影响父目录。重试会检测 `.restore-previous-var-lib-mega2-<tx>` 以及任何 `promoting`/`promoted` 进度。若磁盘代际仍是源代际，则恢复先前载荷，包括原先没有现役载荷的情况。一旦可能已经发生 `generation + 1`，或切代进度处于 `manifest`/`signed`/`tagged`/`override`/`done`，还原严格前滚：绝不在新数据或含糊状态上恢复旧载荷或启动旧容器。同一事务的挂起目录同步会在准入之前完成。

**固定重建、重启策略与残留退役。** 提交之后，生产容器从 `pinned-images-override.yml` 以 `compose up --no-start --force-recreate --pull never` 重建，恢复记录的 `restart_policy` 与 `max_retry_count`，inspect 每个运行镜像 id，然后才启动记录为运行中的服务。`promotable/` 的清理只在切代锁下、且当前围栏事务与所有者匹配时执行。回滚 compose 与 recovery 文件先于围栏删除，围栏最后移除。后续事务的围栏或 `promotable/` 树绝不会被删除。同一事务残留的 `promotable/` 在重试时被隔离，而不会在再次停流后以 `STAGING_RESIDUE` 失败。耐久运行进度记录归档摘要、正式端点与终态读回；已完成事务的重放要求这些证据一致。

#### fence 残留清理与首次开放的 `restore --confirm-destroy` 入口（DL-136）

**fence 残留清理。** 切代提交重签 `.mega2-authority.json` 之后，`cleanup_fence_residue` 删除 `restore-fence-state.json`、`rollback-compose-<tx_id>.yml`、`rollback-recovery-<tx_id>.yml`，并用 `docker image rm` 去掉每个回滚标签。随后 `count_fence_residue` 报告零残留。

**库内 `restore` 入口开放。** 本卡把 `RESTORE_CLI_OPEN` 置为真，`gate_refusal_code("restore")` 返回 `None`。`restore --confirm-destroy` 在归档缺失时返回 `RESTORE_ARCHIVE_MISSING`。归档存在但未接入驱动时返回 `RESTORE_DRIVERS_REQUIRED`。裸 `restore` 仍返回 `CONFIRM_DESTROY_REQUIRED`。打包后的公开 shell 路由仍走 `app.py` 门禁，而 `app.py` 不在本卡写集内，因此 `./deploy-local.sh restore` 带归档或 `--confirm-destroy` 仍以退出码 78 返回 `RESTORE_NOT_YET_ENABLED`。

**生产终态重绑定。** 生产 `mega2` 按正式地址启服之前，还原以分开的 `--target-server-address` 与 `--target-server-port` 执行 DEP-DL-07 重绑定，并再次读取 SQL Catalog Oracle。含绑定的归档若在缺少该终态重绑定的情况下抵达这次启服，即以 `PRODUCTION_REBIND_MISSING` 拒行，因此缺少正式地址终态重绑定的生产启服次数保持为 `0`。

**固定还原序。** `run_restore` 依次执行只读准入、回滚标签与 `rollback-compose-<tx_id>.yml`、围栏落盘、统一排空、`promotable` 暂存、克隆地址重绑定、独享 `verify-clone`、正式地址生产重绑定、`generation + 1` 切代提交（含重签与 pin 稳态），最后清理 fence 残留。共享浮动 `:latest` 标签全程不被改写。

#### 只读 `update --check` 漂移报告（DL-32）

**检查已开放，更新仍关闭。** `./deploy-local.sh --non-interactive update --check` 以及带 `--dry-run` 的同一命令都是只读的。检查成功时退出码为 0，标准输出第一行是 `UPDATE_CHECK_READONLY`。非 `--check` 的 `update` 在 DL-77 之前仍以 `UPDATE_NOT_YET_ENABLED` 关闭。重复或未知选项以退出码 2 和 `UNKNOWN_ARGUMENT` 拒绝。检查读取项目权威清单 `$MEGA2_DEPLOY_DIR/secrets/<project>/deployment-manifest.json`，部署目录默认是 `~/.mega2`。只有该权威文件不存在时才回退到部署根目录的旧清单。权威 `pinned_images` 优先于偶然出现的 `services` 列表。

**输出字段。** 标记之后，报告打印 `update_available`、`compose_drift` 和 `compose_status`（`match`、`drift` 或 `unavailable`）。每个服务行打印 `name`、本地 `RepoDigest`、远端摘要、`changed`、`status`（`unchanged`、`changed` 或 `unavailable`）以及 `docker`。缺少本地摘要时状态为 `unavailable`，原因为 `local RepoDigest evidence is unavailable`。缺少远端摘要时状态为 `unavailable`，原因为 `remote digest evidence is unavailable`。这两种情况都不会报成未变化。同一浮动标签在远端平台摘要与已钉住的子摘要不同时视为有更新。多架构索引摘要会先解析到记录的平台子摘要再比较。设置 `MEGA2_UPDATE_CHECK_NETWORK=1` 时，检查刷新实时仓库证据，不信任过期的 `registry-digests.json`。未设置该标志时，读取权威根或部署目录旁的 `registry-digests.json`。`MEGA2_UPDATE_CHECK_DOCKER=1` 只追加只读的 `docker image inspect`，不会打标签、拉取、停止或启动容器。

**Compose 漂移与 `!override` 冲突。** 记录的基线来自清单上的 `compose_baseline_sha256`，或 `compose-baseline.sha256`，或部署当时 `official-base-compose.yml` 的 SHA-256。当前模板是该部署模式和平台对应的官方 base Compose 文件：`linux-megaui-compose.yml`、`linux-storage-only-compose.yml`、`macos-orbstack-megaui-compose.yml` 或 `macos-orbstack-storage-only-compose.yml`。哈希覆盖文件原始字节。基线或当前官方文件任一无法确立时，`compose_status` 为 `unavailable`，不会编造冲突列表。当前哈希与基线不同时，`compose_drift` 为真，`override_conflicts` 列出本地覆盖里带有真实 `!override` 标签的每个服务。扫描覆盖 `pinned-images-override.yml`、`compose.override.yml` 以及其他 `*override*.yml`。键所在行、下一行、锚点之后以及 flow 写法中的标签都算数。注释、带引号的标量和块标量正文会被忽略。

**双仓发布配对。** 在公开仓库的 `megaui` 模式下，已部署的 `mega2` 标签和 `megaui` 标签都必须是具体的 `X.Y.Z` 版本，包括摘要钉住的 `repo:X.Y.Z@sha256:...` 引用。`latest`、缺失服务或预发布标签均为 `unpaired`。已发布配对来自清单的 `release_evidence` 或 `release-evidence.json`。同一 `mega2` 版本的歧义记录会在用 `megaui` 标签收窄之前检出。匹配要求同一条记录上的一对版本。与已部署版本不符的历史配对为 `unpaired`。私有仓库返回 `not_applicable`，并写明私有仓库没有公开的发布渠道，因此双仓配对不适用。`storage-only` 返回 `not_applicable`，因为该模式只发布一个仓库。

**零写入。** 检查只在读取前后比较清单、`active-tags.json` 和 `*-fence-state.json`。它不改变容器集合，不申请写围栏，不改写权威清单，也不覆盖活跃标签。

#### 任何写入之前的更新预检（DL-21）

`update` 的 Canonical `(1)`–`(3)` 是只读预检。库函数首先在任何整树磁盘快照之前，
以 `UPDATE_PRECHECK_FAILED` 拒绝非法旁路标志 `--skip-pre-backup` 与
`--skip-pre-backup=*`。随后对残留的外部围栏（`backup-fence-state.json`、
`restore-fence-state.json`、遗留的 `rollback-compose-*.yml` /
`candidate-compose-*.yml`，或项目范围内的 `mega2-rollback/<project>/` /
`mega2-candidate/<project>/` 标签）以 `RESIDUAL_FENCE_STATE` 拒行，且磁盘写入为零。
对 fenced、locked、revoked 或 disabled 的写权以 `WRITE_AUTHORITY_FENCED` 拒行。
检查调用 `inspect_local_write_authority(manifest, "update", read_only=True)` 并传入
真实 Docker 客户端，因此权威锚点与项目范围残留标签扫描属于只读调用预算。

预检从 `external_admin_urls` 解析当前模式的管理员，并从 `pg_catalog.pg_roles`
（而不是 `pg_authid`）证明该角色。已连接身份必须与解析出的管理员一致。受管库列表
为空、管理员映射为空，或控制角色与当前模式管理员 URL 不一致时，以
`UPDATE_PRECHECK_FAILED` 拒行。管理员不得为超级用户
（`CONTROL_ROLE_IS_SUPERUSER`）。缺少 PostgreSQL 证据、适配器缺失、空行或畸形行
以 `BACKUP_CONSISTENCY_UNPROVABLE` 拒行。管理员必须持有 `pg_signal_backend`。
控制角色与迁库角色必须在每个受管库上持有直接显式 `CONNECT` 授权，并按角色 OID
核验；即使 `PUBLIC` 同时持有 `CONNECT` 也要核验直接授权。仅靠 `PUBLIC` 或仅靠
继承授权不够。每个业务角色必须在其目标受管库的 `public` schema 上持有 `CREATE`。
角色集合必须满足 `$managed_roles ∩ $control_and_migrator_roles == ∅`。

无关库非共享证明复用 DL-85 的 `_check_unrelated_dbs` 与 `_effective_b_roles`，
覆盖除维护库 `postgres` 以外的每一个非受管库。JSON 列表 ACL、带引号角色名、属主
以及双向继承成员关系都会解析。管理员对每个受管角色所必需的非继承
`ADMIN OPTION` 边会在无关库检查前排除。已证明落入无关库时以
`MANAGED_ROLE_ON_FOREIGN_DB` 拒行。ACL 证据缺失或畸形时以
`BACKUP_CONSISTENCY_UNPROVABLE` 拒行。受管角色在无关库上的会话仍是独立拒行条件。

可选的 `external_mega2_migrator_url` 按 PostgreSQL DSN 解析。用户名与库名会做
百分号解码。会覆盖 `host`、`hostaddr`、`port`、`dbname` 或 `user` 的查询参数一律
拒绝。非 `postgresql`/`postgres` 方案、缺少主机或库名、非法端口或换行一律拒绝。
解析后的身份不得循环指向业务 DSN、迁库 DSN 或管理 URL，且该 URL 角色不得与
`$managed_roles` 重叠。连通性只能通过接收完整 DSN 的注入式只读连接工厂证明；
缺少工厂或探测失败时以 `UPDATE_PRECHECK_FAILED` 拒行。`external_admin_urls`
为空时仍执行该探测，并且不会退回到控制连接上的 `SELECT 1`。不执行迁移。

`CREATEROLE` 属于 Canonical 外置 PG 能力集合。DL-137 在同一预检上强制该能力：
已解析的当前管理身份必须持有 `CREATEROLE`，缺少该位时在纳管之前以
`BACKUP_CONSISTENCY_UNPROVABLE` 拒行。

Canonical `(3)` 仅在全部只读检查通过后执行。写路径同时持有 `root/.lock` 上的
排他 `fcntl.flock` 与 Docker 权威锁，在两把锁内复验写权、锚点、事务身份、围栏
与 PostgreSQL 证明，再调用 `commit_local_write_authority_adoption`。未经证明的
同名 `update-fence-state.json`（包括 `{}`）在纳管前以 `RESIDUAL_FENCE_STATE`
拒行。`docker images` 的非零结果同样失败关闭。已就绪的 `v1` 部署只记录纳管，
不重建锚点。历史或 schema-0 部署会创建认领意图、带标签的 `mega2-auth-*` 卷与
容器以及 v1 清单。Docker 调用次数与锁次数来自实际观测到的客户端调用。演练不取
任何一把锁、不写 Compose 文件。锁释放失败以 `LOCK_RELEASE_FAILED` 报告，既不
掩盖先前的拒绝，也不把已经提交的纳管说成未写入。

Canonical `(4)`–`(5)`（`prepared`、回滚标签与 `rollback-compose-<tx_id>.yml`）以及
Stage A 矩阵属于 DL-90。非检查形态的 `update` CLI 仍以 `UPDATE_NOT_YET_ENABLED`
关闭。

同名 `update-fence-state.json` 只有在 schema 为 `mega2.update-fence-state.v1`、操作为 `update`、项目匹配且事务 id 存在时才算重入。操作互相矛盾时，包括在更新 schema 下写成 `restore`，一律视为残留。无关库证明还会读取 `pg_shdepend` 属主与 `pg_db_role_setting`，解析 `array_out` 的带引号角色名，并通过 `inherited` 展开 `$managed_roles`。没有 Docker 客户端的演练以 `BACKUP_CONSISTENCY_UNPROVABLE` 拒行。中断会先释放两把锁再向外抛出。`update --check` 仍执行 DL-32 只读报告，不会退化成只打印标记。

#### 为一致备份证明 CREATEROLE（DL-137）

在只读写权检查与非超户证明之后，更新预检为已解析的当前管理身份查询
`pg_catalog.pg_roles.rolcreaterole`，而不是沿用过期的 `control_role` 标签。连接身份必须已经与该管理身份一致。`external_admin_urls` 为空时，在接受任何能力位之前以 `UPDATE_PRECHECK_FAILED` 拒行。该值必须是布尔 `true`。适配器缺失、权限错误、空行或畸形行、字符串 `'f'` 或拒绝位，都在演练成功与纳管之前以 `BACKUP_CONSISTENCY_UNPROVABLE` 拒行。同一证明会在 `root/.lock` 与 Docker 权威锁内再执行一次。同一套 Canonical `(1)`–`(3)` 顺序仍然适用：迁库 URL 无循环检验、`$managed_roles ∩ $control_and_migrator_roles == ∅`、控制/迁库角色直接显式 `CONNECT`、`pg_signal_backend`、`pg_auth_members` 加上 SQL 与活跃会话证明库 `B` 非共享，以及 schema `CREATE`。演练不改变清单字节、不取写锁。Canonical `(4)`–`(5)` 与 Stage A 仍属 DL-90。非检查形态的 `update` 仍以 `UPDATE_NOT_YET_ENABLED` 关闭。`update --check` 继续打印 DL-32 只读报告。

#### Compose、旧镜像与外置 PostgreSQL 预检（DL-107）

这些证明在 `precheck_foundations` 里、DL-21 与 DL-137 只读检查之后、纳管之前、任何
`REVOKE CONNECT` 之前执行，演练同样执行。拒行时清单字节不变、不提交、不回收连接。
DL-21 的跳过预备份、迁库、锁与写权证明，以及 DL-137 的 `CREATEROLE` 证明，全部保留。
非检查形态的 `update` 在 `DL-77` 之前仍以 `UPDATE_NOT_YET_ENABLED` 关闭。

`update` Precheck 用 `docker compose version --short` 读取已安装的 Docker Compose
版本。版本必须是最终版 `>= 2.24.4`（`v2.24.4` 与 `2.24.4-desktop.N` 算通过）。
`2.24.4-rc.1` 这类预发布、`3garbage` 这类非法文本，都以
`COMPOSE_OVERRIDE_UNSUPPORTED` 拒行。规格里自带的版本字符串不是这次探测。能力随后
通过渲染一份两文件模型来证明：覆盖文件用 YAML `!override` 标签替换 `env_file`、
`environment` 与 `pull_policy`。帮助文本不是证据。渲染结果必须显示
`pull_policy=never` 且环境字段为空。渲染失败或未被替换时以
`COMPOSE_OVERRIDE_UNSUPPORTED` 拒行。

每个当前受控服务都需要完整的 `old_image_id`（`sha256:` 加 64 位十六进制）。预检通过
`docker ps` 列出实时容器，从 `docker inspect` 读取实时镜像 id，再要求
`docker image inspect` 的 `Id` 等于该 `old_image_id`。实时镜像 id 缺失时，即使本地
仍有该镜像对象也拒行。清单为空、容器缺失、实时镜像不一致，或实时服务未列入清单，
都以 `OLD_IMAGE_UNREADABLE` 拒行。`existed: false` 不是当前服务。名为
`mega2-auth-*` 与 `mega2-lock-*` 的权威/锁容器不是应用服务。

`storage-only` 与 `megaui` 的 `external_admin_url` 都必须是可用的
`postgresql://` 或 `postgres://`。角色与库名会做百分号解码。带连字符的角色名和
`channel_binding` 可以接受。非法端口或缺少某一形态时以
`EXTERNAL_ADMIN_URL_INCOMPLETE` 拒行。可选的 `external_export_url` 默认等于该形态
的管理 URL，并且必须与管理 URL 位于同一主机和端口。给出了但不可用，或位于另一集群，
以 `EXTERNAL_EXPORT_URL_INVALID` 拒行。管理、导出与业务身份分别证明：连接上的
`current_user` 与 `current_database()` 必须等于被选中的 URL。随后的全表、序列与
RLS 读取以导出角色执行。

受管库集合与当前模式核对。`megaui` 要求同时包含 `mega` 与 `megaui`。清单若点名
非受管库，以 `UPDATE_PRECHECK_FAILED` 拒行。

任何回收之前，每个受管库各自执行
`BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY`，并以 `ROLLBACK` 结束，后续语句
失败时同样回滚。关系名来自目录，而不是只信调用方的列表；每次快照保留 schema、OID
与 kind。每张表或分区表在 `lock_timeout='2s'` 下执行
`LOCK TABLE "schema"."name" IN ACCESS SHARE MODE NOWAIT`，然后再读。物化视图只做
选择，不加锁。不同 schema 下的同名关系视为不同对象。加锁后再读一次目录，快照变化
以 `UPDATE_PRECHECK_FAILED` 拒行。调用方给出空表时仍读取目录。目录证据缺失或畸形
则拒行；目录本身证明该库为空时，才算已核实的空读。

序列来自每个受管库的 `SEQUENCES` 目录，而不是只信调用方列表。每个序列以导出角色
检查 `has_sequence_privilege(role, sequence, 'USAGE'|'SELECT')`。缺少 `USAGE` 的
次数与缺少 `SELECT` 的次数之和必须为 0。任一缺口以 `SEQUENCE_PRIVILEGE_MISSING`
拒行，并同时写出两个次数。

碰盘之前，业务 DSN 的角色必须在每个受管库上具备
`has_schema_privilege(role, 'public', 'CREATE')`。若给出按库的 `business_roles`
覆盖，则按该覆盖核验。管理会话上的数据库级 `CREATE` 不算。业务 DSN 缺失、不可用，
或角色缺少 schema `CREATE`，都以 `CREATE_PRIVILEGE_MISSING` 拒行。

RLS 以导出角色对每个合格关系做两次目录读取。两次快照必须相同，且每一行都全量可见。
不一致或 RLS 行不可全见时以 `RLS_READ_MISMATCH` 拒行。

`pg_prepared_xacts` 的查询是
`SELECT count(*)::int FROM pg_prepared_xacts WHERE database = ANY($managed_dbs)`。
受管库列表必须是核对后的完整集合，结果必须恰好一行整数且值为 0。正数以
`EXTERNAL_PG_PREPARED_XACTS_PRESENT` 拒行。缺行、空结果或含糊结果以
`UPDATE_PRECHECK_FAILED` 拒行，不得当成零。

本卡还会给出这些拒绝码：`OLD_IMAGE_UNREADABLE`、`COMPOSE_OVERRIDE_UNSUPPORTED`、
`EXTERNAL_ADMIN_URL_INCOMPLETE`、`EXTERNAL_EXPORT_URL_INVALID`、
`SEQUENCE_PRIVILEGE_MISSING`、`CREATE_PRIVILEGE_MISSING`、`RLS_READ_MISMATCH`、
`EXTERNAL_PG_PREPARED_XACTS_PRESENT`、`UPDATE_PRECHECK_FAILED`。
`update` 本身仍是 `UPDATE_NOT_YET_ENABLED`。

#### 受管 ACL 前像与 postgres 维护库（DL-138）

这些证明在同一次 `precheck_runtime` 里、DL-107 读取之后、任何 `REVOKE CONNECT`
之前执行。采样只读，不写围栏文件，也不改任何数据库 ACL。非检查形态的 `update`，
包括 `./deploy-local.sh update` 与 `update --dry-run`，在 `DL-77` 之前仍以
`UPDATE_NOT_YET_ENABLED` 关闭。以后开放该命令时，仍要先通过下面这些 DL-107 的
Compose 与身份证明；本卡只记录后续阶段要归还的前像。

Compose 能力以 DL-107 的实测为准，不以规格里的版本字符串、也不以
`docker compose` 帮助文本为准。预检读取 `docker compose version --short`，要求
最终版 `>= 2.24.4`，再渲染一份两文件模型：覆盖文件用 YAML `!override` 标签替换
`env_file`、`environment` 与 `pull_policy`。渲染结果必须显示 `pull_policy=never`
且环境字段为空。

身份按库映射。管理、导出与业务 URL 仍分别证明连接上的 `current_user` 与
`current_database()`。全表、序列与 RLS 读取以导出角色执行。前像随后为每个受管库
单独打开会话，并在读取 `pg_namespace` 或 `pg_class` 之前要求
`current_database()` 等于该库。会话若仍停在 `postgres`，即使关系查询返回零行也
拒行。可选的 `external_export_url` 仍按部署形态检查；不可用时以
`EXTERNAL_EXPORT_URL_INVALID` 拒行。

脱离连接的前像保留规范 `external_pg_lock_state` 字段：`orig_managed_db_acl` 与
`orig_datacl`（每个受管库恰好一行 `pg_database`；缺行是 `MANAGED_DB_MISSING`，
行存在但 `datacl` 为 SQL NULL 时保留 NULL），`orig_managed_db_settings`、
`orig_db_settings` 与 `orig_db_gucs` 保存 `{role, config}` 行并保留库级
`setrole = 0`，`orig_connlimit`，带 `nspowner`、`nspacl` 且包含空 schema 的
`orig_schema_table_acl`，`orig_default_acl`，`orig_role_privs`，
`orig_role_connlimits`，`orig_role_memberships`，`lock_phase="unmodified"`，以及
`apply_order`。键是 JSON 字符串。可变目录值会被复制。缺少投影键、或库名不匹配的
行以 `UPDATE_PRECHECK_FAILED` 拒行，不会被当成 SQL NULL。

采样在 `BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY` 中执行，并以 `ROLLBACK`
结束。受管库 ACL 与维护库 `postgres` 的 ACL 在其余样本之前读取，之后再读一次。
整次预检还会比较采样前到调用结束时的 `postgres` ACL。任一漂移以
`POSTGRES_ACL_CHANGED` 拒行。维护库 ACL 不会被改写。

### 绑定挂载权限（DL-10）

向 `dl_volumes` 传入固定的 `engine`、渲染后的 Compose `services` 及 `pull_policy`，命名卷保持不变。探测前按 `pull_policy` 准备服务与辅助镜像，确保验证通过的写入身份与启动时的不可变摘要一致。Compose `user` 优先于镜像 `Config.User`。结合账户信息和 `group_add` 确定 UID、GID 及附加组。官方入口以 root 启动时会降权至 postgres（`gosu postgres`）或 redis。请按实际镜像核对 Redis 的 `999:1000` 覆写及 RustFS 的 `10001:10001`。当前 Mega2 默认 `0:0`，声明 KRD-11 非 root 用户的镜像使用 `10001:10001`。

Rootful 直接映射，启用重映射时按从属区间偏移。Rootless 将容器 ID 零映射至宿主所有者，ID 一对应从属区间起点。UID 或 GID 映射未知时在创建任何父目录或数据目录前中止。确认映射有效后先创建经校验的缺失父目录，再创建叶子目录并单独跟踪其新建状态。写入身份在挂载点及 `PGDATA` 内创建、重命名并删除临时文件。仅对位于受保护父目录下、标识未改变且本次新建、空且独占的目录执行非递归属主修复。重试前请先检查 AppArmor 审计事件或 SELinux 重标错误；若宿主审计日志已确认策略拒绝，则跳过修复并立即中止。若 AppArmor 或 SELinux 已启用且失败原因仍不明确，同样跳过修复。

`compose_gen.apply_volume_mounts` 按 `(role, target)` 将返回的 `:Z`、`:z` 或 `:ro` 挂载标签合并进最终部署的 `deploy-local.compose.yml` 并保留既有挂载选项。SELinux Enforcing 下独占可写目录使用 `:Z`，共享可写目录使用 `:z`。只读密钥、证书和配置始终只用 `:ro`。

Compose 渲染并固定摘要后，`apply_stack` 将固定引擎和 `services` 经管道传给 `dl_volumes`（`./deploy-local.sh platform volumes`），将返回标签合并进最终 Compose 文件并在启动前校验。未知 UID 或 GID 映射在创建任何绑定前输出 `UNKNOWN_UID_MAP`。写入被拒绝时输出 `VOLUME_DENIED`，并在标准错误或宿主审计日志确认时标明 AppArmor 或 SELinux。`./deploy-local.sh platform volumes --dry-run` 输出 `DRY_RUN_FORBIDDEN`，并且不启动探测容器。

### 本地 Traces 与 Cedar 选项

| 选项 | 部署行为 |
| --- | --- |
| `traces.enabled` | 布尔值，默认为 `false`。启用后仅向 `mega2` 注入 Traces 配置。 |
| `traces.server_id` | 首次启用时省略此项，安装程序会生成并保存随机 UUID。服务自身不会生成该值。后续运行沿用原值，停用后再启用也不变。 |
| `traces.scope` | 可选的非空白字符串。仅在启用 Traces 时注入。 |
| `cedar.enforcement` | 默认为 `off`。主干模式要求 `off`。评审模式还允许 `shadow` 和 `enforce`。机器人认证要求 `enforce`。 |
| `cedar.policy_path` | 可选的本地文件，供部署检查使用。`--non-interactive` 模式下，文件不存在或路径指向目录时会在写盘前中止。服务仅接收已启用的执行模式。 |

显式传入空值、空白、格式错误或全零的 UUID 时，更新会在写盘前中止。已启用的持久化配置必须包含该 ID。使用 `--print-config` 可预览生效配置，且不会保存更改。

将 `P` 设为已存在的项目私有目录。向以下命令的标准输入传入扁平 JSON 对象，然后运行向导。

```bash
./deploy-local.sh --state "$P/state.json" --non-interactive
```

### 本地部署的 OCI、制品和 Git 选项

Compose 覆盖配置只将这些选项注入 `mega2`。请使用不带引号的 JSON 布尔值 `true` 和 `false`。

- `oci.enabled` 和 `artifacts.enabled` 默认为 `true`，分别控制镜像仓库和仓库制品 API。`oci.accept_user_tokens` 默认为 `false`。仅存储模式下的用户令牌管理还要求启用 OCI 并配置网站 API 地址。
- `oci.max_upload_chunk_bytes` 默认为 `1G`（1073741824 字节）。使用无前导零的十进制正整数，可附加 `B`、`K`、`M`、`G` 或 `T`，每级乘以 1024。请勿超出无符号 64 位整数范围和可用内存。即使关闭 OCI，非法单位也会在写入前被拒绝。
- 仍支持 `oci.max_layer_size` 和 `MEGA2_OCI_MAX_LAYER_SIZE`。显式选项优先于环境变量。新旧选项同时指定时字节数必须一致。所有提供的大小都必须合法。
- `git.anonymous_access` 默认为 `true`，控制匿名克隆和拉取。评审模式请省略 `git.push_auth`。仅存储模式要求使用 trunk 并禁用 SSH receive-pack。使用 `token` 时需配置推送令牌，仅在受控网络中使用 `none`。后者允许匿名写入，若禁用匿名读取则触发 `git_push_auth_conflict`。

将 JSON 对象传到标准输入，写入项目覆盖文件。

```bash
./deploy-local.sh --flags --non-interactive "$P/flags.json"
```

### MegaUI 自动化与飞书单点登录

部署 §2.1 的 MegaUI 栈时，通过标准输入传入扁平 JSON 对象。开关使用 JSON 布尔值，凭据使用字符串。省略未用的凭据，并限制输入文件的访问权限。

- 用 `megaui.site_name` 设置站点和工作区名称，用 `megaui.admin_emails` 设置以逗号分隔的管理员邮箱，用 `ai.base_url`、`ai.api_key`、`ai.model` 配置 AI。
- `megaui.auth.mode` 可选 `standard` 或 `enterprise`。设置 `megaui.email.enabled`，用 `megaui.email_provider` 选择 `test`、`smtp` 或 `resend`。用 `megaui.email_from` 指定发件人。SMTP 必须提供 `megaui.smtp_host`。`megaui.smtp_port` 使用 1 到 65535 的整数，`megaui.smtp_user` 与 `megaui.smtp_password` 需成对提供。Resend 必须提供 `megaui.resend_key`。
- 启用 `megaui.sms.enabled` 时提供 `megaui.sms.account_id` 和 `megaui.sms.auth_token`。启用 `megaui.oauth.enabled` 时至少提供一组凭据，可选 `megaui.google_id` 和 `megaui.google_secret` 或 `megaui.github_id` 和 `megaui.github_secret`。通道开关设为 `false` 时不注入该通道的凭据。
- 将 `megaui.feishu.enabled` 设为 `true` 即选择企业飞书登录。写入前必须同时提供 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`。只有 `megaui-next` 接收飞书凭据和密钥。`--print-config` 和运行日志中各项均应显示为 `<redacted>`。
- 省略 `ENTERPRISE_OTP_HMAC_KEY` 时复用已有密钥，首次使用时从 32 个安全随机字节生成。安装器以 `0600` 权限原子写入 `private/ENTERPRISE_OTP_HMAC_KEY`。普通 `wipe` 保留密钥以维持身份绑定。手动替换时必须将恰好 32 字节编码为 43 个规范的无填充 base64url 字符。若包含填充符 `=`、长度不符或含 `A–Z`、`a–z`、`0–9`、`-`、`_` 之外的字符，写入前即拒绝。

将凭据通过标准输入传入以下命令，预览时改用 `--print-config`。

```bash
./deploy-local.sh --apply "$P"
```

### 使用自备 TLS 证书

默认模式为 `tls.mode=auto-ca`。选择 `tls.mode=custom` 时，将 `tls.cert_file` 设为可读的 PEM 证书链路径，服务器证书放在首位。将 `tls.key_file` 设为匹配的未加密私钥路径（权限为 `0600` 或 `0400`）。启动前，OpenSSL 会检查证书与私钥是否匹配、证书是否过期以及信任链是否有效。SAN 必须覆盖绑定的 IP 和所选的 DNS 名称（如有）。

使用公共可信证书链时，省略 `tls.ca_file` 即可使用 OpenSSL 默认信任库，无需提供 `ca.crt`。使用私有签发机构时，将 `tls.ca_file` 设为其 CA 证书包路径。自备模式不会创建 `ca/`，Nginx 仅以只读方式（`:ro`）挂载所提供的文件。

检查时通过标准输入提供 TLS 对象。运行向导时导出 `DL_TLS_CERT`、`DL_TLS_KEY` 和可选的 `DL_TLS_CA` 文件路径。

```bash
./deploy-local.sh --custom-tls "$IP" "$DNS"
```

### 自动管理私有 CA

默认模式 `tls.mode=auto-ca` 创建权限为 `0700` 的 `ca/` 目录。仅通过可信渠道向客户端分发 `ca/ca.crt`。将 `ca/key.pem` 和 `tls/key.pem` 保存在主机上，权限均为 `0600`。

重跑时，安装器检查 CA 证书与私钥是否匹配。若不匹配或存在冲突的 `ca/ca.key`，安装器会在任何更改前停止签发。CA 剩余有效期至少为 398 天时，签发有效期为 397 天的 `tls/server.crt`，SAN 包含绑定的 IP 和可选域名。剩余有效期不足 398 天时，安装器发出预警并阻止自动续签，保留所有文件原状。请手动轮换 CA 并更新客户端信任配置。

`--dry-run` 仅读取并检查现有文件，不创建目录、证书或私钥。

在项目目录执行以下只读检查。

```bash
./deploy-local.sh --dry-run "$P" "$IP" "$DNS"
```

## 15. macOS OrbStack 项目名（DL-43）

在 macOS 上，逻辑项目 `mega2` 保留容器名 `mega2-rustfs` 和主机路由 `http://mega2-rustfs.orb.local:9000`。其他逻辑项目，包括与 Compose YAML `name` 相同的名字（例如 `mega2-macos`），使用 `{project}-rustfs`，并把所有未被显式覆盖的 `mega2-rustfs.orb.local` URL 改写为 `http://{project}-rustfs.orb.local:9000`。

这些 URL 里的容器端口始终是 `9000`，即使宿主机 S3 发布端口改变。Compose 网络内部的 `http://rustfs:9000` 保持不变。显式网关或自定义 URL 不会被改写。先后渲染两个项目时，彼此的输出互不影响。Linux 渲染不会加入 Orb 容器名。

## 16. 十一个角色端口（DL-25）

`options_schema.py` 正好登记十一个角色端口：`ports.mega2_http`、`ports.ssh`、`ports.postgres`、`ports.redis`、`ports.rustfs_api`、`ports.rustfs_console`、`ports.web`、`ports.collab`、`ports.gateway_web`、`ports.gateway_git`、`ports.gateway_object`。每个端口的范围是 1 到 65535。小于 1 的值在写任何文件之前失败。先前的 `ports.mega2_ssh` 与 `ports.gateway_ssh` 仍保留声明。

默认值与四份根 Compose 文件及既有 schema 一致：HTTP 9000、SSH 2222、Postgres 15433、Redis 16380、RustFS API 29000、RustFS 控制台 29001、网页 7001、协作 7002、网关 8443 / 9443 / 10443。RustFS 控制台的容器端口是 9001，只有显式设置宿主端口时才发布。SSH 是一个角色：外部入口时宿主端口是网关映射，Mega2 监听 12222（若该端口与网关端口相同，则改为 12223）。

数据库、Redis、RustFS、Mega2、网页和协作绑定 `127.0.0.1`。只有外部网关使用 `access.bind_ip`。默认绑定不是 `0.0.0.0`。未启用的角色，包括 storage-only 模式下的网页和协作，不参加冲突检查。两个启用角色落在同一绑定地址和端口时，报错同时带上两个键名，并且不写文件。

与根文件不同的发布集合，按服务只输出一次 `ports: !override`，里面是该服务的全部发布映射。Linux 上 Mega2 HTTP 的变化写进 host network 命令，而不是 `ports` 列表。没有变化的发布端口仍由根文件表达。四份根 Compose 文件保持原样。

## 17. 宿主端口探测（DL-83）

在 Compose up 之前，对每个启用的宿主绑定做一次 TCP bind 探测。探测套接字会立刻关闭。端口已被占用时渲染中止：诊断里写明配置键，退出状态为非零，并且不写覆盖文件。

`ports.auto_avoid` 从占用端口的下一个开始，最多查看 64 个候选，给出一个空闲端口。它只返回建议，不把冲突的覆盖文件写出去。修改某个端口时，只重算依赖该端口的自动 URL。已经写明的值，包括写明的公开 URL 或数据库 URL，保持原样。

同一项目且容器仍在运行的监听，视为自己的端口，重装时不因此中止。其他项目的监听，或已经停止的记录，不能豁免。

## 18. 镜像与重启策略（DL-26）

九个镜像键取自四份根 Compose 文件：`images.mega2`、`images.postgres`、`images.redis`、`images.rustfs`、`images.rustfs_init`、`images.megaui_next`、`images.megaui_collab`、`images.website_db_init`、`images.nginx`。在操作者设置 `images.tag` 之前，摘要和仓库主机名保持不变。

非空且已写明的 `images.tag` 会改写每个渲染引用的标签，并去掉末尾的 `@sha256` 摘要。`registry.example:5000` 这样的仓库端口仍留在名称里。`images.pull_policy` 取 `always`、`missing` 或 `never`，渲染出的服务使用该策略。

`runtime.restart_policy` 对长期运行的服务默认是 `unless-stopped`，包括 `rustfs-init`。`website-db-init` 始终是 `restart: "no"`。storage-only 输出不包含 `megaui-next`、`megaui-collab` 和 `website-db-init`。镜像引用里如果有控制字符或换行，会在写任何文件之前被拒绝。四份根 Compose 文件保持原样。

#### 只读更新检查（DL-32）

`update --check` 逐服务比较运行中的 RepoDigest 与候选摘要，把浮动标签远端摘要的变化
视为有可用更新，并计算官方基础 Compose 文件的哈希。哈希漂移时，检查列出本地 Compose
片段中带有 `!override` 键的每一个服务。

megaui 公共发布通道的版本对来自已发布的发布证据。私有仓库与 storage-only 布局各自给出
公共双仓配对不适用的具体原因。检查打印 `UPDATE_CHECK_READONLY`，不改动容器、标签、
围栏或清单。非检查形态的 `update` 仍以 `UPDATE_NOT_YET_ENABLED` 关闭。

#### 直到围栏的五个单调子阶段（DL-90）

阶段依次为 `prepared`、`updating_intent`、`fencing_services_and_db`、
`stage_b_mutating` 与 `writes-open`。回退抛出 `PHASE_REGRESSION`。

`prepared` 在 `0700` 目录内以 `0600` 写入 `update-fence-state.json`，包含 11 字段
服务快照，且不停止、不打标签。写入在部署锁内使用私有临时文件、`fsync`、替换和父目录
同步。此阶段崩溃从已落盘围栏重入，意图残留与围栏残留为零。`updating_intent` 是纯意图
阶段：在任何 `REVOKE CONNECT` 之前写入 `acl_revert_intent`，并从 `pg_database`、
以 `current_database()` 读取的逐库 `pg_class`、角色设置和角色连接上限记录完整受管
ACL 前像。该阶段不取写锁、不停容器、不写回滚标签或 `rollback-compose`。
`acl_revert_intent` 已落盘且完成态围栏标记尚未持久化时崩溃，包括
`stop_barrier_started` 尚未写下的崩溃，都按精确前像归还受管库 ACL。归还路径不是
`GRANT CONNECT ... TO PUBLIC`，postgres 维护库 ACL 保持不变。重入只删除该事务自己的
产物，不删除无关 compose 文件。

停服中断不把阶段记成 `fencing_services_and_db`，磁盘阶段保持 `updating_intent`。
重入会归还服务前像与 ACL 前像；在围栏完成前，宿主机端口 `15433` 与 RustFS 保持可写。
成功路径按固定排空顺序执行：`REVOKE CONNECT -> stop -> scoped terminate -> 零写者`。
第一次变更前先核对作用域。再按 `apply_order` 对每个受管库执行带引号标识符的
`REVOKE CONNECT ON DATABASE <db> FROM PUBLIC, <managed_roles>`，并确认每个受管角色
失去 `CONNECT`、控制角色仍保持 `CONNECT`。第一次改服务前，在磁盘阶段仍为
`updating_intent` 时写入 `stop_barrier_started`。随后对每个 `existed==True` 服务执行
`--restart=no`、`stop`，并核对 `running`、`restart_policy`、`status` 三字段。然后对
`pg_catalog.pg_stat_activity` 按受管库与受管角色做作用域 `pg_terminate_backend`，
确认写者为零，并关闭宿主机 `15433` 与外部 RustFS。只有排空和两道写屏障都成功后，
才持久化 `fencing_services_and_db`。`existed` 为假的服务不停。控制角色保持可连，
无关库 `B` 保持可写。目录行为空或畸形时失败关闭。缺失、过期或事务不匹配的围栏拒绝推进。

备份复用既有 `DL-19` / `DL-73` / `DL-67` / `DL-88` / `DL-105` 路径。候选镜像只消费
预检 `@sha256` 摘要，并打入 `mega2-candidate/<project>/<service>:<tx_id>`，全程不改
共享 `:latest`。Canonical Row 3 与 Row 4 在需要 mega2 迁移，却缺少独立迁移支持或
`external_mega2_migrator_url` 时，以 `MEGA2_STANDALONE_MIGRATE_UNSUPPORTED` 拒行。
非 `--check` 的 `update` 保持 `UPDATE_NOT_YET_ENABLED`。

#### 隔离 verify-clone、候选预拉与 Stage A 行矩阵（DL-139）

任何生产变更之前，预检按预检 `@sha256` 摘要拉取每个候选服务，检查本地镜像 id，
并且只打 `mega2-candidate/<project>/<service>:<tx_id>` 标签。共享 `:latest` 在拉取
前后按仓库、标签和完整镜像 id 映射比较，包括已有标签被改指或删除。清单摘要不会
被当成本地镜像 id。每个服务各自的摘要与检查得到的 id 写入 `update-fence-state.json`。

双镜像 `--help` 探针在同一次预检中、候选预拉之后、`prepared` 之前执行。每次探针都是
针对真实旧镜像与候选镜像 id 的
`docker run --rm --network none --entrypoint mega2 <image_id> service rebind-storage-identity --help`。
结论要求退出码为 0，并且帮助文本包含 `--database-url-fd`、`--target-server-address`、
`--target-server-port`、`--expected-identity-json` 与 `--mode`。两项结论冻结进
`update-fence-state.json`。未完成的围栏在部署锁内拒绝，先前围栏字节保持不变。

踢除之后，围栏复核 `pg_prepared_xacts == 0`，仍有预备事务时以
`EXTERNAL_PG_PREPARED_XACTS_PRESENT` 拒行。该拒绝会归还服务前像与受管 ACL 前像；
因为完成态围栏标记尚未写下，宿主机端口 `15433` 与 RustFS 保持可写。

隔离 `verify-clone` 只根据三类证据判定 `needs_mega2_migration`：`seaql_migrations`、
`queue_control` 种子与 `qualified_metadata_family`。调用方传入的证据字符串被忽略。
证据缺失以 `INIT_EVIDENCE_AMBIGUOUS` 拒行。`needs_website_db_init_change` 仅在
`has_website_db_init` 为真时测量，也就是 megaui 形态；storage-only 不计算该标志，
mega2 漂移也不会把它置真。Canonical 行 1 是 storage-only 且 mega2 增量为零。行 2 是
megaui 且 mega2 增量与网站初始化变更都为零。行 3 是 storage-only 且存在 mega2 增量。
行 4 是 megaui 且存在 mega2 增量或网站初始化变更。行 3 与行 4 在需要 mega2 迁移，
却缺少独立 `mega2 service migrate` 支持或 `external_mega2_migrator_url` 时，以
`MEGA2_STANDALONE_MIGRATE_UNSUPPORTED` 拒行。备份复用既有 `DL-19` / `DL-73` /
`DL-67` / `DL-88` / `DL-105` 路径。排空顺序仍是
`REVOKE CONNECT -> stop -> scoped terminate -> 零写者`。非 `--check` 的 `update`
保持 `UPDATE_NOT_YET_ENABLED`。

#### Stage A 回滚标签、行判定与重绑定预检（DL-108）

`arm_rollback` 只把每个服务已冻结的 `image_id` 打成
`mega2-rollback/<project>/<service>:<tx>`，并原子写出带
`pull_policy: never` 的 `rollback-compose-<tx>.yml`。它不停容器。标签已写而
Compose 文件尚未落盘时崩溃，`stop_barrier_started` 仍为假，恢复不会把该窗口当成已停服。

排空顺序是：对每个受管角色 `REVOKE CONNECT`，再 `docker update --restart=no`、
`docker stop`，然后 `docker inspect` 核对 `running=false`、`restart_policy=no`、
`status=Exited`。围栏只在该检查之后写下 `stop_barrier_started`。缺少或冲突的
`image_id` 在任何停服之前拒行。

重绑定只读围栏里旧镜与候选镜的 `help_probe`。探针是
`docker run --network none --help <image_id>`。任一镜像缺少
`--target-server-address` 时，先于 GC-06 返回 `MEGA2_IDENTITY_REBIND_UNSUPPORTED`。
目标地址必须是具体字符串，`None` 不等于 `None`。两镜都支持该标志且地址一致时，
Stage A 返回 `DEFER-DL-04`，不回收、不停服。目录神谕读取
`pg_catalog.pg_control_system()`、`to_regclass('mst2_metadata_namespace')`、
`pg_database.oid`、`pg_namespace.oid` 以及 `mst2_route_scope_valid` 的
`pg_get_functiondef`。不带 `--check` 的 `update` 仍是 `UPDATE_NOT_YET_ENABLED`。

#### 预备意图与停服屏障（DL-90）

`phase_prepared` 在 `0700` 的权威根下以 `0600` 写入 `update-fence-state.json`。
服务元组是规范的 11 个字段。不打标签，也不停容器。写入之后崩溃时，恢复先重读围栏，
再只删除这份属于本事务的文件。

`phase_updating_intent` 采样 `pg_catalog.pg_database` 与 `pg_catalog.pg_class`，
保存 `orig_managed_db_acl` 和 `orig_role_connlimits`，并在任何 `REVOKE` 之前置
`acl_revert_intent`。`stop_barrier_started` 保持为假。恢复按记录的角色授权回放 ACL，
前像里没有 `PUBLIC` 时不授予 `PUBLIC`，也不改维护库 `postgres` 的 ACL。

`phase_fencing` 先回收受管角色，再 `--restart=no`、停止并 inspect，然后才发布
`subphase=fencing_services_and_db`。终止后端使用 `pg_stat_activity` 且
`usename = ANY(受管角色)`，绝不包含控制角色。库 `B` 不回收。宿主端口 15433 与
RustFS 可写标志只在标记之后关闭。停止失败时不发布 fencing 标记，并从停服前快照归还
ACL 与重启策略。`update` 仍是 `UPDATE_NOT_YET_ENABLED`。

#### 候选摘要拉取与隔离副本证据（DL-139）

受管角色被踢出之后，Stage A 再次查询 `pg_catalog.pg_prepared_xacts`，条件是
`database = ANY(managed_dbs)`。缺行以 `UPDATE_PRECHECK_FAILED` 拒行。计数为正以
`EXTERNAL_PG_PREPARED_XACTS_PRESENT` 拒行，并由 `rollback_refusal` 归还 ACL、重启策略
和运行状态，然后只删除本事务的 compose 文件和标签。

`pull_candidates` 只拉取 `repo@sha256:<digest>`，并只打
`mega2-candidate/<project>/<service>:<tx>`。本地镜像 id 来自 `docker image inspect`，
而不是把仓库摘要当成 id。已有 `:latest` 映射若被改指，以 `LATEST_TAG_MUTATED` 拒行。

`needs_mega2_migration` 与 `needs_website_db_init_change` 来自显式的隔离副本类别
`absent`、`stamp_match`、`stamp_drift`。缺少键是 `INIT_EVIDENCE_AMBIGUOUS`，不是静默匹配。
网站证据不从 mega2 类别抄来，storage-only 永不置网站标志。第 3 行和第 4 行同时要求
可用的迁移命令和 `external_mega2_migrator_url`；缺任何一项都是
`MEGA2_STANDALONE_MIGRATE_UNSUPPORTED`。帮助探针在预拉之前对旧镜和候选镜分别执行
`docker run --network none --help <image_id>`，并把两份结果写入围栏。
`update` 仍是 `UPDATE_NOT_YET_ENABLED`。

#### 拒行回滚与真正正向的延期（DL-140）

真正的正向重绑定（`needs_rebind`，两镜都声明 `--target-server-address`，且目标地址
是具体且一致的字符串）保持 `DEFER-DL-04`。`run_stage_a` 在 `REVOKE`、打标签或停服之前
返回该码。N/N 与 N/Y 在探针落盘之后不再改 ACL、标签或围栏。Y/N 指围栏探针没有该能力，
结果是 `MEGA2_IDENTITY_REBIND_UNSUPPORTED`，同样零变更。

`rollback_refusal` 是 `run_stage_a` 的拒行路径。它只授予前像里的角色来归还受管 ACL，
重新启动原先在跑的服务，并且只删除 `mega2-rollback/<project>/...:<tx>`、
`mega2-candidate/<project>/...:<tx>` 以及本事务的 compose 文件。围栏最后删除，且只有
`docker update` 与 `docker start` 都返回 0 之后才删。共享 `:latest` 永不删除。
Y/Y 在 Stage B 中断时保留 `pre_stop_services` 里的停服前镜像、重启策略和运行位。
`update` 仍是 `UPDATE_NOT_YET_ENABLED`。

### 连接权限与写前采样

业务登录组成 `$managed_roles`，不得与 `$control_and_migrator_roles` 中的管理、导出、初始化、迁库和指定属主角色重叠。请先拆分共享角色。使用非超级用户。管理身份须拥有已存在的受管库，并持有 `CREATEROLE` 及对每个受管角色无条件的仅管理授权（`ADMIN OPTION` 且关闭继承，即 `NOINHERIT` / `INHERIT FALSE`，无论是否关联其他库）。所有控制与迁库角色都需对每个已存在的受管库直接授予 `CONNECT`。拒绝 `PUBLIC` 与其他第三方的连接授权。业务角色须能在已存在受管库的目标 schema `public` 中 `CREATE`。每个已存在的受管库还须包含 `public` schema，其中的全部对象属主均须为非超级用户；已存在的网站对象属主会一并纳入 `$control_and_migrator_roles`（须与 `$managed_roles` 互斥、对所有已存在受管库直接持有 `CONNECT`、可通过网站迁库角色成员关系继承到达，且仅当未用作已配置 DSN 登录身份时允许关闭 `LOGIN`）。引擎迁库连接上限至少为 4 或无限制。当 `database.external_prebuilt=false` 且通过 `database.external_db_init_admin_url` 查询 `pg_database` 确认网站目标库尚未创建时，预检会跳过该未建库的逐库属主、`CONNECT`、ACL、`CREATE` 与 `REVOKE CONNECT` 检查并将其记入 `absent_dbs`，同时继续校验所有已存在的受管库、全部已配置角色及无关库 B 的隔离性。

在完整采样窗口内，安装器通过多条独立只读查询核对角色、成员关系（含实际继承）、依赖、ACL 与会话在采样点的一致性（并在逐库重读 ACL 之后再次重读角色、成员与数据库列表），以排除与无关库 B（不含维护库 `postgres`）共用登录或继承组的情况。`external_pg_lock_state` 保存库级 ACL、设置、角色连接上限、schema 和表的 ACL 前像以及 `absent_dbs`。唯一拟用的封连语句是针对已存在受管库的 `REVOKE CONNECT`，预检不执行它，也不修改维护库 `postgres`。

管理身份还须持有 `pg_signal_backend` 成员权（PostgreSQL 16+ 须具备可继承的 `USAGE`；PostgreSQL 15 及更早版本在使用 `NOINHERIT` 时检查 `MEMBER`，向后端发信号前需先执行 `SET ROLE pg_signal_backend`）。缺少可用的 `pg_signal_backend` 权限、迁库角色仅靠继承获得 `CONNECT`，或将受管角色授予受管集合与指定管理身份之外的任何角色（包括无关库 B 中使用的登录角色），都会在写入前中止。在 PostgreSQL 16+ 上，若曾由其他 `CREATEROLE` 角色创建受管角色，请收回其遗留的创建者授权或通过指定管理身份重建该角色；请由数据库管理员分离登录并核对直接授权后重试。

## 19. Traces 服务标识与 Cedar 策略开关（DL-08）

`options_schema.py` 登记安装器与 `compose_gen.py` 消费的 Traces 与 Cedar 开关：

| 选项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `traces.enabled` | boolean | `false` | 启用 Traces 归档服务。 |
| `traces.server_id` | string | 自动生成 | 规范非全零 UUID；首次开启时生成并持久化。 |
| `traces.scope` | string | 未设置 | 可选非空 scope 标签，注入为 `MEGA_TRACES__SCOPE`。 |
| `cedar.enforcement` | enum | `off` | `off`、`shadow` 或 `enforce`；非 `off` 时必须 `monorepo.push_policy=review`。 |
| `cedar.policy_path` | path | 未设置 | Cedar 策略文件；enforcement 非 `off` 时必填。 |
| `monorepo.push_policy` | enum | `trunk` | `trunk` 或 `review`。 |

首次开启 `traces.enabled` 会生成 version 4 非全零 UUID，并记为 explicit 且持久化
（`provenance` 为 `generated`），后续加载可复用既有 `traces.server_id`。非法的
`traces.server_id` 会在写入任何状态之前以 `INVALID_TRACES_SERVER_ID` 拒收；在
`traces.enabled=true` 时显式传入空值或 null 的 `traces.server_id` 会以
`TRACES_SERVER_ID_REQUIRED` 拒收，而 `traces.enabled=false` 时允许缺少
`traces.server_id`。纯空白的 `traces.scope` 会在写盘前以 `INVALID_VALUE` 拒收，
且 `traces.scope` 中的 `$` 会在 Compose YAML 输出边界转义为 `$$`。`traces.enabled`
开启时，`compose_gen.py` 仅向 `mega2` 服务注入 `MEGA_TRACES__ENABLED`、
`MEGA_TRACES__SERVER_ID` 与可选的 `MEGA_TRACES__SCOPE`；`cedar.enforcement` 为
`shadow` 或 `enforce` 时注入 `MEGA_CEDAR__ENFORCEMENT`、`MEGA_CEDAR__POLICY_PATH`
与 `MEGA_MONOREPO__PUSH_POLICY=review` 以对齐 `src/config/validate.rs`；所有开关
关闭时不向任何容器环境注入变量。`--non-interactive` 模式下，若 `cedar.policy_path`
不是已存在的普通文件，则在变更生效前以 `CEDAR_POLICY_FILE_MISSING` 中止。安装门控
`dl08_cedar_install_guard` 会逐一核验每条 `MEGA_CEDAR__ENFORCEMENT`（同时支持
YAML 映射与列表语法）是否为 `off`、`shadow` 或 `enforce`，在存在
`MEGA_MONOREPO__PUSH_POLICY` 时核验其为 `review`，并直接从 Compose 文件或状态读取
`MEGA_CEDAR__POLICY_PATH` 校验普通文件存在性。

```bash
./deploy-local.sh --set traces.enabled=true --print-config
./deploy-local.sh --set cedar.enforcement=shadow --set monorepo.push_policy=review \
  --set cedar.policy_path=/etc/mega2/team.cedar --print-config
```

#### 摘要拉取、证据类别与行矩阵（DL-139）

作用域踢除之后重新检查 `pg_catalog.pg_prepared_xacts`，必须仍为零。目录行缺失时
失败关闭。存在挂起两阶段事务时抛出 `EXTERNAL_PG_PREPARED_XACTS_PRESENT`。候选
镜像只以预检摘要 `repo@sha256:<64 hex>` 拉取，并且只打成
`mega2-candidate/<project>/<service>:<tx_id>`。共享的 `:latest` 标签永不改动。
`candidate-compose-<tx_id>.yml` 在 `finally` 中删除。

证据类别为 `absent`、`stamp_match` 与 `stamp_drift`。只有 `stamp_drift` 表示需要
变更。含糊证据抛出 `INIT_EVIDENCE_AMBIGUOUS`。`needs_website_db_init_change`
使用同一组三类。需要 mega2 迁移且独立迁移不受支持时，storage-only 为第 3 行、
megaui 为第 4 行，均抛出 `MEGA2_STANDALONE_MIGRATE_UNSUPPORTED`。旧镜像与候选
镜像的 help 探测在 `updating_intent` 写入 `update-fence-state.json`。Canonical
Stage A 随后预拉候选镜像，并在作用域踢除后复核 `pg_prepared_xacts`。非
`--check` 的 `update` 保持 `UPDATE_NOT_YET_ENABLED`。

#### 回滚标签、阶段 A 与重绑定拒行（DL-108）

Canonical `(5)` 在停服前写入项目回滚标签
`mega2-rollback/<project>/<service>:<tx_id>`，并原子写出引用该标签的
`rollback-compose-<tx_id>.yml`。Canonical `(4)` 仍是 `prepared` /
`updating_intent` 边界，不写这些产物。

第 1 行（`storage-only`，`delta==0`）与第 2 行（`megaui`，`delta==0`，未配可选
`external_mega2_migrator_url`）各自跳过 Stage B，且 `restore_entries` 为空。
Stage A `verify-clone` 只消费 `update-fence-state.json` 中的 `help_probe`。
GC-06 桩在缺少 `--target-server-address` 时以 `GC06_UNSUPPORTED` 拒行，不匹配时
以 `GC06_TARGET_MISMATCH` 拒行。SQL 目录核对读取
`pg_catalog.pg_control_system()`，漂移时抛出 `PG_IDENTITY_METADATA_MISMATCH`。
需要重绑定但没有 `DEP-DL-07` 时，以 `MEGA2_IDENTITY_REBIND_UNSUPPORTED` 拒行，
且 ACL、停服与围栏写入均为零。非 `--check` 的 `update` 保持
`UPDATE_NOT_YET_ENABLED`。

#### 重绑定矩阵与同代恢复（DL-140）

真实正例（需要重绑定且具备 `DEP-DL-07`）返回 `DEFER-DL-04`，且变更为零。回滚
全程不改共享 `:latest`。N/N、N/Y 与 Y/N 三格不改 ACL、不停服、不写围栏。Y/N
抛出 `MEGA2_IDENTITY_REBIND_UNSUPPORTED`。

子阶段为 `stage_b_mutating` 且 `stop_barrier_started` 已置位时发生中断，仍执行
同代恢复。拒行路径通过 `GRANT CONNECT` 与目录复读归还 PostgreSQL 前像，恢复原先
运行的服务与 restart policy，并且不留下围栏、过渡文件或 rollback/candidate
标签。非 `--check` 的 `update` 保持 `UPDATE_NOT_YET_ENABLED`。

#### 隔离网络上的阶段 B 迁移器（DL-48）

仅当 `needs_mega2_migration` 或 `needs_website_db_init_change` 为真时才持久化
`stage_b_mutating`。四行矩阵如下：

| `needs_mega2_migration` | `needs_website_db_init_change` | `stage_b_mutating` / `stage_b_helpers` | 注入环境 | 完成标记 |
|---|---|---|---|---|
| 假 | 假 | 不落盘；不启动助手 | 无 | 不写入 |
| 真 | 假 | 启动前落盘 | `MEGA_DATABASE__DB_URL`、`DATABASE_ADMIN_URL`，指向 `127.0.0.1:5432` | `mega2 service migrate` 成功前 `website_db_init_completed` 为假，成功后为真 |
| 假 | 真 | 启动前落盘 | `DATABASE_URL`、`DATABASE_ADMIN_URL`，指向 `127.0.0.1:5432` | `website-db-init` 成功前为假，成功后为真 |
| 真 | 真 | 启动前落盘 | `DATABASE_URL`、`MEGA_DATABASE__DB_URL`、`DATABASE_ADMIN_URL`，指向 `127.0.0.1:5432` | 两个助手都成功前为假，成功后为真 |

两个标志都为假时围栏不进入 Stage B，也不启动助手。任意助手启动前，先把
`stage_b_helpers` 登记到 `update-fence-state.json`。内置拓扑以分离方式启动带
数据目录的临时 PostgreSQL（`--network none`），辅助容器以
`--network container:<pg>` 连接 `127.0.0.1:5432`。助手 DSN 改写到该回环地址。
密钥写入权限为 0600 的环境文件，不把 `-e KEY=value` 放到 docker 参数上。不发布
主机端口。仅当 `needs_website_db_init_change` 为真时向 `website-db-init` 注入
`DATABASE_URL`。Stage B 启动前要求外置受管库写锁已持有，助手退出时不执行
`GRANT` 解锁。助手失败时 `website_db_init_completed` 保持为假。写锁保持到
DL-77 `writes-open` 或 DL-49 回滚。非 `--check` 的 `update` 保持
`UPDATE_NOT_YET_ENABLED`。打开该门控的生产调用方由 DL-77 负责。

#### 阶段 B 期间的外置 PostgreSQL 锁（DL-79）

外置 Stage B 不复用内置 `--network none` 助手。助手加入可达的 bridge
网络，并在各 DSN 中保留已配置的外置主机。任意助手启动前，Stage B 先确认
`managed_dbs` 与 `apply_order` 是排除库 `B` 的同一唯一集合，再执行
`REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC, <managed_roles>`，
并用 `has_database_privilege(..., 'CONNECT')` 复验：受管角色均已失去
CONNECT，`$control_and_migrator_roles` 全员仍保持 CONNECT。随后执行
`SELECT pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity WHERE datname = ANY($managed_dbs) AND usename = ANY($managed_roles) AND pid <> pg_backend_pid()`。
库 `B` 保持可读可写：Stage B 读取 `B` 的专用值，执行可逆写入，再读回原值。
`website-db-init` 以迁移器登录，而不是已被锁定的 `mega_app`。助手环境不设置
全局 `PGOPTIONS`。按 DSN 追加的 `options=` 使用 `%20` 做 URL 编码，合并进已有
`options`，并保留原始查询串。mega2 迁移器 DSN 使用
`external_mega2_migrator_url`，并带
`-c default_transaction_read_only=off -c role=<mega2_schema_owner>`。
`DATABASE_ADMIN_URL` 只带 `default_transaction_read_only=off`；解码后若出现
`role=` 则拒行。`MEGA_DATABASE__DB_URL` 仅在需要 mega2 迁移时出现。写锁保持到
DL-77 `writes-open`。非 `--check` 的 `update` 保持 `UPDATE_NOT_YET_ENABLED`。

#### 五步同代回滚（DL-49）

同代回滚仅在子阶段为 `stage_b_mutating` 时运行，且围栏中的 `project`、
`tx_id` 与 `generation` 必须与本次恢复请求一致。步骤依次为
`block_connections`、`remove_helpers`、`restore_images`、`restore_acl`、
`clear_phase`。其他阶段不运行，也不还原备份。重入时先对受管库执行
`REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC, <managed_roles>`，
并确认受管角色不能重新连接。随后停清 `stage_b_helpers` 并确认助手已不存在；
助手本来就不存在视为成功，其他引擎失败则保留围栏。然后用
`SELECT pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity WHERE datname = ANY($managed_dbs) AND usename = ANY($managed_roles)`
踢除会话。同代备份在重新开放访问前还原并核验。容器经
`rollback-compose-<tx_id>.yml`（`image: <rollback_tag>`）以及
`compose up --force-recreate --pull never` 重建，再 inspect `.Image` 是否等于
各服务的 `old_image_id`。旧镜像缺失时不拉取，并以 `ROLLBACK_IMAGE_MISSING`
拒行，手工指引使用记录中的仓库摘要 `repo@sha256:`，不用候选摘要或本地镜像
ID。外置前像按逆 `apply_order` 归还，包括 `orig_managed_db_acl`、
`orig_managed_db_settings` 与 `orig_role_connlimits`，并复读目录。库 `B`
全程保持可写。非 `--check` 的 `update` 保持 `UPDATE_NOT_YET_ENABLED`。

#### 冷回滚与身份重绑定（DL-113）

同代恢复在缺少 `DEP-DL-07` 时拒绝物理绑定或请求重绑定。Stage A 写前预检在写入
围栏、rollback 标签、停服或 ACL 变更之前抛出
`MEGA2_IDENTITY_REBIND_UNSUPPORTED`。记录的 bridge 地址缺失，或与当前 bridge
地址不一致时，同样拒行。已具备 `DEP-DL-07` 的正例重绑定返回 `DEFER-DL-04`，
并把 `update-fence-state.json` 留在 `stage_b_mutating`。真实二进制重绑定仍属
`DEFER-DL-04`。

当冷 `PGDATA` 恢复同时给出源路径与目标路径时，回滚只在受管会话排空且再次核验
`pg_prepared_xacts` 之后复制目录。复制先写到目标旁的暂存目录，树哈希一致后才
发布。符号链接按原样保留。存在 `postmaster.pid` 时拒绝复制。GC-06 桩读取围栏
中的 `help_probe`，并核对 `--target-server-address` 与记录地址。缺少探针时拒绝
恢复。SQL Catalog Oracle 读取 `pg_control_system().system_identifier`、
`to_regclass('mst2_metadata_namespace')`、数据库 OID、schema OID、
`pg_get_functiondef('mst2_route_scope_valid(text)')` 以及绑定的服务器地址。
不一致时抛出 `PG_IDENTITY_METADATA_MISMATCH`。

`pg_prepared_xacts` 在 `REVOKE CONNECT` 之前检查一次，并在定向
`pg_terminate_backend` 之后再检查一次。排空期间新出现的预备事务抛出
`EXTERNAL_PG_PREPARED_XACTS_PRESENT`，并保留围栏。回滚核对本操作自己的
`tag`、`pull` 与 `rmi` 参数；若本操作点名了浮动 `:latest`，则在归还 ACL 之前
抛出 `LATEST_TAG_MUTATED`。共享 daemon 上其他项目的 `:latest` 变化不记到本次
回滚。

随后的复位由 DL-141 负责：各项目
`mega2-active/<project>/<service>:current` 与各
`manifest.pinned_images` 回到该服务记录的 `old_image_id`，并原子重写
`$AUTHORITY_ROOT/pinned-images-override.yml`。围栏、
`rollback-compose-<tx_id>.yml`、`candidate-compose-<tx_id>.yml`、
`mega2-rollback/` 标签与 `mega2-candidate/` 标签只在该复位成功后删除。
DL-113 恢复检查成功后，由 DL-141 执行该复位。非 `--check` 的
`update` 保持 `UPDATE_NOT_YET_ENABLED`。

#### 钉回旧镜像并清理过渡残留（DL-141）

同代恢复之后，回滚原子重写 `$AUTHORITY_ROOT/pinned-images-override.yml`，
使每个服务钉到各自记录的 `old_image_id`，并带 `pull_policy: never`。
`mega2-active/<project>/<service>:current` 与对象形态的
`manifest.pinned_images` 回到同一按服务记录的镜像 ID。回滚集合之外的既有
钉扎保留在清单中。恢复停服前记录的 `restart_policy`，并且只启动记录中
`was_running` 为布尔真的服务。受管角色会话按定向 `pg_terminate_backend`
谓词踢除，受管写者数量为 0。清理只删除本项目本事务的
`rollback-compose-<tx_id>.yml`、`candidate-compose-<tx_id>.yml`、
`mega2-rollback/<project>/` 标签与 `mega2-candidate/<project>/` 标签。
这些删除成功后才最后移除围栏。其他项目的过渡标签与共享 `:latest` 保持不动。
`DEP-DL-07` 重绑定拒绝与 `MEGA2_IDENTITY_REBIND_UNSUPPORTED` 仍是上文
DL-113 门控。非 `--check` 的 `update` 保持 `UPDATE_NOT_YET_ENABLED`。

#### 候选摘要钉死与切换前检查（DL-69）

服务切换前，`prepare_commit` 读取本事务记录的候选镜像 ID，并在 Stage A、
启动前与启动观察点 inspect Docker。任一不一致抛出 `IMAGE_DRIFT_BLOCKED`，
报错写明 `deploy-local.sh update`。第 1 行 `storage-only` 与零增量的第 2 行
`megaui` 跳过数据还原，该路径上的还原条目数为 0。本项目本事务的助手在切换前
停止并删除，外来容器名拒行。外置 PostgreSQL 写锁在每个已围栏的切换前阶段，
包括零增量路径，都从 `has_database_privilege(..., 'CONNECT')` 读取，并在
`verify-clone` 之后再查一次。该窗口内出现 GRANT 则拒绝切换。`verify-clone`
比较检查前后 SQL 返回的 `cl_webhook_outbox` 行与保存行，行数相同但内容变化
也算变动。筹备过程不 tag、pull 或删除浮动 `:latest`。迁移完成后，
`website-db-init` 只渲染一次，使用不可变镜像、`pull_policy: never`、
`env_file: !override []`、`environment: !override {}` 以及
`command: ["/bin/sh", "-c", "exit 0"]`。storage-only 布局不包含该服务。
外置锁保持到 DL-77 `writes-open`。非 `--check` 的 `update` 保持
`UPDATE_NOT_YET_ENABLED`。

#### 稳态固定、writes-open 与开放的 update 命令（DL-77）

升级成功后，每个项目标签 `mega2-active/<project>/<service>:current`
指向该服务自己的候选镜像 ID，对象形态的 `manifest.pinned_images`
写入同一 ID，并保留 `image_ref`、`image_id` 与 `repo_digests`。
共享浮动 `:latest` 只用于观察是否变化。本次升级不 tag、不 pull、
也不删除 `:latest`。同一 daemon 上其他项目改动 `:latest` 不记到本次
升级。本操作自己的 `tag`、`pull` 或 `rmi` 参数若点名 `:latest`，则拒绝。

`$AUTHORITY_ROOT/pinned-images-override.yml` 以 `pull_policy: never`
固定每个服务。`website-db-init` 只出现一次，并带
`env_file: !override []`、`environment: !override {}` 与
`command: ["/bin/sh", "-c", "exit 0"]`。之后的 `deploy-local.sh`
`deploy`、`start` 或 `rebuild` 在命中这些钉扎时传入 `--pull never`
并挂载该覆盖文件。`deploy-local.sh` 之外的裸 `docker compose up`
不在该边界内。

清单提交耐久之后，围栏才记录 `writes-open`。该提交之后，原先在运行的
服务会按各自候选镜像重建，恢复记录中的重启策略，并在声明成功前读回
运行状态、镜像 ID、重启策略与健康状态。外置 PostgreSQL 只在该
提交之后按逆 `apply_order` 解锁，并且只向围栏记录的持有者授予
`CONNECT`，以恢复受管 ACL 前像。
`os.replace` 之前崩溃，或 `os.replace` 之后目录 `sync` 失败时，
在 resume 证明清单持有候选钉扎、本事务与下一 generation 之前，
不授予 `CONNECT`、不重开生产入口、也不恢复 outbox。resume 只完成
一次对账。同一事务的第二次 resume 不再次授权。下一次升级以本事务
的 `writes_open_unlocked` 为 false 开始。清理只删除本项目本事务的
过渡文件与标签，并保留钉扎文件。

`deploy-local.sh update` 已开放。`update --dry-run` 执行只读预检，
仅在预检成功时打印 `UPDATE_DRY_RUN_PREFLIGHT`。没有清单的空部署目录
视为 dry-run 成功且不写盘。清单损坏，或残留 backup、restore、update
围栏时失败关闭且不写盘。`IMAGE_DRIFT_BLOCKED` 同时写明
`deploy-local.sh update` 与 `--accept-image-drift`。

非检查的 `update` 需要 `MEGA2_UPDATE_PG_DSN` 或 `MEGA2_PG_DSN`、
`MEGA2_UPDATE_CANDIDATE_DIGEST` 中的候选摘要或
`MEGA2_UPDATE_CANDIDATES` 中的按服务摘要、`MEGA2_PROJECT`
的在线 Compose 服务，以及带标签的 `mega2-auth-<project>` 卷和
正在运行的容器。每个服务按自己的仓库解析并钉扎。该命令持有项目锁，
拉取这些摘要，执行升级事务，重启候选服务，并且只在 `writes-open`
解锁且服务读回一致之后打印 JSON 结果。缺少 DSN 或候选摘要时失败关闭。
数据库密码通过客户端环境传递，不进入进程参数列表。

#### 冷数据回滚与重绑定闸门（DL-113）

没有 `DEP-DL-07` 的物理绑定在任何复制之前以
`MEGA2_IDENTITY_REBIND_UNSUPPORTED` 拒行，目标保持未动。同主机上的内置 PostgreSQL
按字节回滚冷 `PGDATA`。桥接 IP 漂移、GC-06 桩不匹配与 SQL 目录不匹配都在复制之前拒行。
真正的正例重绑定返回 `DEFER-DL-04` 并且不复制。

回滚永不修改另一个项目的 `:latest` 标签。回滚排空期间 `pg_prepared_xacts` 必须为零，
否则在任何部分应用之前抛出 `EXTERNAL_PG_PREPARED_XACTS_PRESENT`。

#### 钉住旧镜像并清除过渡残留（DL-141）

回滚原子重写 `pinned-images-override.yml`，钉住旧镜像标识，且 `pull_policy: never`。
复位之后，`mega2-rollback` 标签、`mega2-candidate` 标签、回滚 Compose、候选 Compose
与 `update-fence-state.json` 的残留为零。钉扎文件保留。

记录的重启策略被恢复。只有 `was_running` 为真的服务被启动。
`mega2-active/<project>/<service>:current` 与 `manifest.pinned_images` 指向
`old_image_id`。世代不递增。受管角色会话被终止，写入者归零。

#### 切换前锁定候选摘要（DL-69）

在 `stage_a`、`before_start` 与 `start`，候选摘要必须始终等于 `candidate_image_id`。
不一致时抛出 `IMAGE_DRIFT_BLOCKED`，消息点名 `deploy-local.sh update`。零增量的
storage-only 与 megaui 布局的 `data_restore_entries` 为空。

切换前 `stage_b_helpers` 残留为零。阶段为 `stage_b_mutating` 时，外置 PostgreSQL
写锁仍然持有。verify-clone 不改变 `cl_webhook_outbox`。拉取候选镜像永不触碰
`:latest`。网站命令为 `["exit", "0"]`。`update` 保持关闭。

#### 写入开放的稳态与 update 命令（DL-77）

成功时把 `mega2-active/<project>/<service>:current` 与 `manifest.pinned_images`
改指向 `candidate_image_id`，并递增世代。钉扎覆盖包含 `pull_policy: never`、
`env_file: !override []`、`environment: !override {}` 与 `command: ["exit", "0"]`。
加载 shell 适配器时，钉扎拉取标志打印 `never`。

只有持久同步完成之后才解锁。`os.replace` 之后目录同步失败时授权保持为空，直到
`complete_pending_sync`；再次进入后只解锁一次，恢复已保存的 outbox，并且只打开生产
一次。第二次续跑是重复，不再授权。漂移指引点名 `deploy-local.sh update`。
`update --dry-run` 打印 `UPDATE_DRY_RUN_PREFLIGHT`。成功后不留围栏、过渡 Compose、
回滚标签或候选标签。稳态钉扎文件保留。回滚不递增世代。

#### `migrate export` 写前预检：写权、外置 PostgreSQL SQL 证明与唯一 `freeze_manifest`（DL-22）

**先持锁并扫残留（正式步骤 1）。** `assert_export_entry_clear()` 在任何目录查询之前执行。`locks_held` 必须为真（否则 `FREEZE_LOCKS_REQUIRED`），并且必须提供带 `orphan_freeze_tags()` 的 Docker 读者（否则 `MIGRATE_RESIDUAL_READER_REQUIRED`）。已存在的 `pre_freeze_state.json`、`rollback-compose-*.yml` 或孤儿冻结标签以 `FREEZE_RESIDUAL_PRESENT` 拒行。

**其次才是只读写权准入。** `migrate_export_authority()` 调用 `inspect_local_write_authority(manifest, "migrate_export", read_only=True)`。仅洁净活跃部署（或已完成切主的 `cutover_committed`）且没有 `active_grant` 时放行。`cutover-frozen`、`migrated-out`、`revoke_unfreezing`、`PENDING`、`committing`、`REVOKED` 与 `freezing_failed` 在查询前以 `AUTHORITY_STATE_BLOCKED` 拒行。`freezing_failed` 只用于保持导出关闭，不是 `migrate unfreeze` 的准入态；解冻仍只接受 `cutover-frozen`。

**外置 PostgreSQL SQL 证明。** `ReadOnlyPg.query` 在驱动看到文本之前拒绝一切非单条 `SELECT`，包括 `UPDATE`、`TRUNCATE`、`SET ROLE` 以及 `WITH d AS (DELETE ...) SELECT 1`（`WRITE_BEFORE_FREEZE`）。管理员（第一个控制角色）必须是持有 `CREATEROLE` 的非超级用户。专用导出读者可以没有 `CREATEROLE`，但不得是超级用户，且必须持有 `pg_signal_backend`。每个受管库（含 `views`）都必须对该施权前提可见。`$managed_roles ∩ $control_and_migrator_roles == ∅`。每个控制角色以及导出角色（即使调用方漏写了导出角色）都必须在每个受管库上持有直接、非 `PUBLIC` 的 `CONNECT`。同一被授予者的多条 ACL 会合并，带引号的角色名也能匹配。

**无关库 `B` 隔离证明。** 缺省 `B` 是 `BACKUP_CONSISTENCY_UNPROVABLE`，不是静默通过。成员关系用 `pg_get_userbyid(roleid/member)` 读取（`pg_auth_members` 没有 `rolname` 列）。仅与库同名的角色不被豁免；受管角色的控制角色成员可以。受管角色继承的组会在 ACL、会话与所有权检查之前展开。所有权使用 `pg_shdepend.refobjid` 且 `refclassid = 'pg_authid'::regclass`，并另查 `pg_database.datdba`。`B` 上的 `PUBLIC` `CONNECT` 会被记录，但本身不构成通过或失败。每个受管库都检查 schema `CREATE`，且 `current_database()` 必须等于该库（`EXTERNAL_PG_SCHEMA_CREATE_MISSING`）。

**唯一 `freeze_manifest`。** 采样真实查询 `orig_schema_table_acl`、`orig_default_acl`、`orig_role_memberships`、`orig_role_connlimits`、按库的 `pg_settings` 以及角色级 `pg_db_role_setting`。采样 `datacl` 与 `CONNECT` 证明不一致则为 `PREIMAGE_DRIFT`。`project`、`deployment_id` 与 `generation` 必须匹配已检视的权威（`FREEZE_MANIFEST_IDENTITY`）。库条目重复为 `FREEZE_MANIFEST_DUPLICATE`；库映射不等于 `apply_order` 为 `FREEZE_MANIFEST_INCOMPLETE`。维护库 `postgres` 永不是受管库，且不接受 ACL 写。

**零痕迹拒签。** 预检失败时盘上零改动：不写 `pre_freeze_state.json`、不打回滚标签、不执行 `rename`、不触碰容器。本快照内公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。模块适配器 `dl_migrate` / `dl_migrate_export` / `dl_migrate_unfreeze` 对同一关闭入口分别以 `MIGRATE_EXPORT_NOT_YET_ENABLED` 与 `MIGRATE_UNFREEZE_NOT_YET_ENABLED` 拒行。

#### 无关库隔离证明不可成立（DL-142）

**读回失败即拒签。** `DL-22` 的无关库证明读取同实例库 `B` 的 `pg_database`、`pg_auth_members`、`pg_stat_activity` 与 `pg_shdepend`。探针中断、目录报错、`pg_database` 无对应行，或者所有权 `count(*)` 缺失、为空或不是单一整数，都在任何冻结动作之前以 `BACKUP_CONSISTENCY_UNPROVABLE` 拒行。唯一可接受的空证明是真实计数为零。成员关系仍用 `pg_get_userbyid(roleid/member)`（`pg_auth_members` 没有 `rolname` 列），所有权仍用 `pg_shdepend.refobjid` 且 `refclassid = 'pg_authid'::regclass`。该拒签保持权威根目录逐字节不变：不写 `pre_freeze_state.json`、不打回滚标签、不发出任何非单条 `SELECT` 语句。

#### Class A 独享挂点与 Linux `D(unit)`（DL-91）

**独享挂载组。** 任何冻结写之前，`check_mount_groups_exclusive()` 解析每个 bind 及其挂点。源必须已作为真实目录存在、与挂点同设备、恰在挂点下一层，并且名字属于 `mount_groups[mp]`。`src_path == mp`、符号链接、嵌套路径、重复源、跨设备路径，或仅仅是 bind 基名而不在组内，一律 `STORAGE_FENCE_UNPROVABLE`。目录列表只允许这些成员、`lost+found`、macOS 元数据名（`.Trashes`、`.Spotlight-V100`、`.fseventsd`、`.DocumentRevisions-V100`、`.TemporaryItems`、`.DS_Store`、`.VolumeIcon.icns`、`.apdisk`）、`.mega2-frozen-*`，以及本清单项目的 `.mega2-owner-<project>`。其他项目的属主标记视为外来条目。列表还允许规范兄弟文件 `.mega2-owner-<role>-<digest>.json`，但对当前被列举的挂点必须同时满足：角色是 `postgres`、`redis`、`rustfs` 或 `mega2` 之一；它指向的 bind 是本冻结清单中 `mount` 恰为该挂点的 bind，绝不是另一挂点的 bind；12 位十六进制摘要正是 `compose_gen.owner_marker_path()` 按规范物理 bind 路径推导出的值；该标记物理上位于该挂点根目录；它是以 `O_NOFOLLOW` 打开的普通文件，绝不是符号链接或目录；且其记录的 `project`、`role` 与 `realpath` 与本冻结清单及该 bind 一致。未声明 `role` 的 bind 接受四种角色中的任意一种；声明了 `role` 的 bind 只接受该角色。从其他挂点复制来的标记、JSON 中写着其他项目的标记、不是普通文件的标记或未知角色，都视为外来条目并以 `STORAGE_FENCE_UNPROVABLE` 拒签。

**Linux 平台证明。** `/etc/fstab` 经 `lstat`，不得是符号链接或非常规文件。`class_a_precheck()` 为每个 `mount_groups` 键推导 systemd 挂载单元，并在全部 6 个持久层加 7 个 `/run/systemd/*` 根上扫描完整 `D(unit)`（`<unit>.d`、每个 `<prefix>-.mount.d` 与 `mount.d`）。drop-in 目录和文件都不跟随链接：符号链接、列目录失败、文件不可读或非 UTF-8 都是 `STORAGE_FENCE_UNPROVABLE`，而不是空扫描。`fstab` 分支上任何带 `[Mount]` `What`/`Where`/`Type`/`Options` 的 drop-in 都冲突。native `.mount` 分支唯一豁免的是 `/etc/systemd/system/<unit>.d/99-mega2-freeze.conf`（或重定向层列表中的同一槽位），且其 `[Mount]` 选项含 `ro` 不含 `rw`。同名文件出现在别处，或内容为 `Options=rw`，都算冲突。`migrate_export_preflight(..., class_a=...)` 对刚构建的清单执行该证明；拒签仍然零写入。Darwin Class A 只调用 `diskutil` 与 `/sbin/mount`，绝不调用 `findmnt` 或 `systemctl`。

**CLI 门控保持关闭。** 公共安装器（含 `--non-interactive`）对 `migrate export --intent=cutover` 回答 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，对 `--intent=drill` 回答 `MIGRATE_EXPORT_NOT_YET_ENABLED`，对 `migrate unfreeze` 回答 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`，退出码均为 78。进程内 `migrate_cli` 适配器仍以 `MIGRATE_EXPORT_NOT_YET_ENABLED` 拒绝 export，因为 shell 路由在进入模块之前就选定了 cutover 拒绝码。`app.py` 不改。

#### Darwin `fstab`/`vifs`/独立卷与 prepared 事务（DL-109）

**独立挂载卷。** `/private/etc` 用 `lstat` 核查为真实目录，不把它当作 `diskutil` 磁盘查询。`darwin_etc_volume_precheck()` 对每个 `mount_groups` 挂点及根目录执行 `diskutil info -plist`，要求字典 plist、规范化且有效的 `VolumeUUID`、明确的挂载点，并证明挂点 UUID 与根 UUID（大小写无关）不同，且不在 `/` 或 `/System/Volumes/Data`。缺失、空白或矛盾的证据一律 `STORAGE_FENCE_UNPROVABLE`。

**vifs 与持锁。** `open` 之前的 `ps -axo comm=` 与 `pgrep -x vifs` 只证明明确发现 vifs（`FSTAB_LOCK_BUSY`）或有效的无匹配。`ps` 失败、`pgrep` 状态不是 0/1，或 `pgrep` 零输出，都是 `STORAGE_FENCE_UNPROVABLE`；探测失败绝不静默放行。该进程快照不提供无竞态证明。跨阶段的实际保证是持续持有的 `O_NOFOLLOW`、无 `O_CREAT`、非阻塞排他 `flock`，以及身份与 SHA-256 复核。获取锁时保留原始 `lstat` 身份，检查普通文件类型，并同时比较持锁描述符与当前路径；任一失败都关闭描述符；释放后丢锁也拒签。`class_a_precheck(system="Darwin")` 现包含 vifs 探测、fstab 存在性与持锁证明。

**Prepared 事务。** `migrate_export_preflight()` 发出且仅发出 `SELECT count(*) AS pending FROM pg_prepared_xacts WHERE database = ANY(%s)`，参数是受管库列表。受管库计数大于零以 `EXTERNAL_PG_PREPARED_XACTS_PRESENT` 拒行。缺行、空字段、畸形计数或多行都是 `BACKUP_CONSISTENCY_UNPROVABLE`，绝不静默当作零。无关库 `B` 不在绑定列表中，因此 `B` 的 prepared 事务仍可放行预检，且不写任何冻结状态。公共 CLI 路由仍是上文两条关闭的 intent 与 unfreeze，含 `--non-interactive`。

#### 阶段 1 冻结记录、钉扎、屏障与改名（DL-68）

**变更前准入。** `run_phase1_freeze()` 在整个写入口期间同时持有运行态 `mega2-lock-<project>` 容器锁与 `$AUTHORITY_ROOT/.lock` 项目 `flock`，复核锁归属，把 project 透传给 `inspect_local_write_authority()` 复查只读导出写权，执行残留扫描（`pre_freeze_state.json`、`rollback-compose-*.yml` 与孤立 `mega2-rollback/<project>/*` 标签，`FREEZE_RESIDUAL_PRESENT`），在任何变更之前以 `FREEZE_STATE_PG_LOCK` 拒绝被收窄的 PostgreSQL 范围，执行完整 Class A 证明（含 Darwin `vifs`/`fstab` 持锁与受管库 `pg_prepared_xacts` 计数），并在写入任一权威锚点之前校验内存中的 `pre_freeze_state` 与完整改名映射。第二次冻结、外来挂点条目、prepared 事务或已存在的目标路径都不会改清单或源目录。只有显式 `no_external_pg` 才允许空的 `apply_order`；内置 `PGDATA` 不必虚构受管库。检查返回 `adopt_legacy` 或 `adopt_schema0` 的首次遗留或 `schema=0` 写权，只在全部只读预检通过之后才以 `commit_local_write_authority_adoption()` 提交纳管，绝不提前；两个锚点签名的正是纳管后的那份清单。

**持久阶段记录。** `0600` 文档在 `prepared`、`tagged`、`compose`、`revoking`、`revoked`、`stopped` 与 `phase1` 各重写一次，若 `prepared` 之后锚点写入失败还会写 `anchor-pending`，因此冻结失败总留下可恢复记录。它包含统一标准 11 字段服务元组 `(service, existed, cid, image_ref, image_id, repo_digests, rollback_tag, rendered_compose_sha256, was_running, restart_policy, max_retry_count)`、来自 `docker image inspect`（不是容器 inspect）的 `RepoDigests`、渲染 Compose 摘要、计划中的 `src -> frozen` 列表，以及仅限 bind 根与首层条目的有界 POSIX 模式采集。`prepared` 记录已保存计划的回滚 Compose 文件名 `rollback-compose-<tx>.yml`。回滚标签是 `mega2-rollback/<project>/<tx>:<service>`，始终带显式 tag 分量，因此 Docker 绝不会补上 `latest` 默认值；停服前按镜像 id 创建，绝不改写 `:latest`，`freeze_rollback_tag()` 另会拒绝字面 `:latest` 与任何不在 `mega2-rollback/` 下的引用。`rollback-compose-<tx>.yml` 为 `0600`，使用 Compose 服务名，并在停服前写入 `image: <rollback_tag>` 与 `pull_policy: never`。

**屏障与改名。** `REVOKE CONNECT` 在第一条语句之前先持久化为 `revoking`，只有在完整读回之后才变为 `revoked`，因此在第二个库上中断也绝不会留下持久的 `unmodified`。读回要求每个受管角色的 `CONNECT` 必须是显式 false，每个控制角色的 `CONNECT` 必须仍为 true。停服屏障使用捕获的容器 id，而不是 Compose 服务名，且只有三个 inspect 值同时一致才算关闭：`State.Running` 为 false、`HostConfig.RestartPolicy.Name` 为 `no`、`State.Status` 为 `exited`。改名先整体预检，任一冻结兄弟路径已存在就在第一次改名前以 `FREEZE_RENAME_COLLISION` 拒签；随后逐路径以原子 no-replace 原语改名，因此预检之后才出现的目标路径以 `FREEZE_RENAME_COLLISION` 拒签而不被替换，缺少该原语的主机以 `FREEZE_RENAME_ATOMIC_UNSUPPORTED` 拒签，源缺失是独立的 `FREEZE_RENAME_SOURCE_MISSING`；每次改名后都对源与目标的父目录 `fsync`，因此 `phase1` 记录之后崩溃也不会丢失目录变更。`chmod -R a-w` 仍留给 `DL-74`。私有文件使用随机独占且 `O_NOFOLLOW` 的临时名，因此预先放置的 `<file>.tmp` 符号链接绝不是写入目标。

#### 冻结子卡：保持关闭的解冻 CLI 与幸存的归属标记（DL-143）

**解冻 CLI 保持关闭。** 公共安装入口（含 `--non-interactive`）在参数解析之后以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。本快照中模块适配器 `migrate_gate_state()["migrate unfreeze"]` 为假，进程内 `migrate_cli(["unfreeze"])` 适配器以同一拒绝码拒行。本卡保持该 CLI 关闭，也不开放任何其他 `migrate` 门控。

**归属标记在 Phase 1 改名后仍在。** 规范标记是 `compose_gen.owner_marker_path(<bind>, <role>)`，即挂载根下的兄弟文件 `.mega2-owner-<role>-<digest>.json`，绝不在 bind 目录内。Class A 接受当前被列举挂点上本冻结清单 bind 的这一精确兄弟文件，并继续接受旧的兄弟文件 `.mega2-owner-<project>`。该接受不是基名匹配：摘要来自生产者助手按规范物理 bind 路径推导的值，标记必须物理上位于该挂点根目录，必须是以 `O_NOFOLLOW` 打开的普通文件，且其记录的 `project`、`role` 与 `realpath` 必须与本冻结清单及该 bind 一致。未声明 `role` 的 bind 接受 `postgres`、`redis`、`rustfs`、`mega2` 四种角色中的任意一种；声明了 `role` 的 bind 只接受该角色。`run_phase1_freeze()` 只移动 bind 树，因此该标记留在原路径且字节不变，绝不会被复制进冻结目录。外来标记——错误摘要、错误挂点、错误项目、与声明角色不符、未知角色，或不是普通文件的同名条目——在任何锚点、打标、封连、停服或改名之前以 `STORAGE_FENCE_UNPROVABLE` 拒签。

**回滚标签、顺序与改名原子性。** 回滚标签是 `mega2-rollback/<project>/<tx>:<service>`，带显式 tag 分量，因此任何引用都不会解析为 `latest`。停服顺序仍是 `REVOKE CONNECT`、按库读回、基于捕获容器 id 的三字段屏障，然后改名。改名先整体预检，持久记录保存 `planned_renames`；随后逐路径以原子 no-replace 原语改名，因此预检之后才出现的目标路径以 `FREEZE_RENAME_COLLISION` 拒签而不被替换，缺少该原语的主机以 `FREEZE_RENAME_ATOMIC_UNSUPPORTED` 拒签，源缺失为 `FREEZE_RENAME_SOURCE_MISSING`；每次改名后都对父目录 `fsync`。`chmod -R a-w` 仍推迟到 `DL-74` 完成 PostgreSQL 导出之后。

#### Class A 预检：独享挂载组与 systemd `D(unit)` 扫描（DL-91）

**独享挂载组。** 写入任何冻结状态之前，`freeze_manifest` 的每个 bind 都必须位于各自的 `mount_groups[mp]` 之下，且 `src_path == mp` 一律拒绝。`check_mount_groups_exclusive()` 逐个列举挂载点，只接受本项目自有 bind 基名、`.mega2-owner-*` / `.mega2-frozen-*` 标记、`lost+found` 与 macOS 元文件（`.Trashes`、`.Spotlight-V100`、`.fseventsd`、`.DocumentRevisions-V100`、`.TemporaryItems`、`.DS_Store`、`.VolumeIcon.icns`、`.apdisk`）；出现其它条目即说明该盘被他人共用，预检以 `STORAGE_FENCE_UNPROVABLE` 拒行。

**六层持久目录与 `D(unit)`。** `dropin_dir_names()` 把单个挂载单元展开为完整 drop-in 家族 `D(unit) = {<unit>.d} ∪ {<prefix>-.mount.d} ∪ {mount.d}`（例如 `srv-data.mount` 覆盖 `srv-data.mount.d`、`srv-.mount.d` 与 `mount.d`）。`scan_dropin_conflicts()` 遍历全部六个持久层——`/etc/systemd/system.control`、`/etc/systemd/system`、`/etc/systemd/system.attached`、`/usr/local/lib/systemd/system`、`/usr/lib/systemd/system`、`/lib/systemd/system`——以及 `/run/systemd/*` 各根，报告每个定义 `[Mount]` `What`/`Where`/`Type`/`Options` 的 drop-in 或符号链接。`/etc/fstab` 本身经 `lstat` 核查：符号链接或非普通文件同样拒签。

**分支语义。** `fstab` 分支下任何 `[Mount]` drop-in 都阻断；原生 `.mount` 分支下仅高优（`>= 99-mega2-freeze.conf`，幂等自身文件除外）drop-in 或符号链接阻断，因为只有那一层才会盖过持久冻结配置。

**Darwin 零 Linux CLI。** Darwin 的 Class A 预检只调用 `diskutil info -plist` 与 `/sbin/mount`，且 `run_darwin_tool()` 直接拒行 `findmnt` 与 `systemctl`：macOS 路径不依赖任何 Linux 工具。所有 Class A 拒签——外部条目、`src_path == mp`、符号链接 `fstab`、冲突 drop-in、不受支持的宿主——统一使用 `STORAGE_FENCE_UNPROVABLE` 并在现场零改动：不写 `pre_freeze_state.json`、不停容器、不 `rename`。本卡内公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

#### 免 `O_CREAT` 的 Darwin `fstab` 预检与 `pg_prepared_xacts` 守卫（DL-109）

**独立 `/private/etc` 卷。** `darwin_etc_volume_precheck()` 确认 `/private/etc` 为真实目录，并读取它与 `/` 的 `diskutil info -plist`：该卷必须携带 `VolumeUUID`，不得是根卷（`MountPoint` 为 `/` 或 `/System/Volumes/Data`），也不得与根卷的 UUID 相同。任何失败均为 `STORAGE_FENCE_UNPROVABLE`。

**`vifs` 忙锁。** `darwin_vifs_precheck()` 检查 `ps -axo comm=`（基名 `vifs`）与 `pgrep -x vifs`。只要 `/usr/sbin/vifs` 正在运行，迁移预检即在查看 fstab 之前以 `FSTAB_LOCK_BUSY` 拒行，因此预检永不与受支持的写者竞争。

**免 `O_CREAT` 的存在性核查与锁。** `probe_fstab_existence()` 只用 `lstat`——文件不存在时绝不调用 `os.open`，因此预检永不创建空的 `/private/etc/fstab`；符号链接或任何非普通文件类型以 `STORAGE_FENCE_UNPROVABLE` 拒行。文件存在时，`acquire_darwin_fstab_lock()` 以 `O_RDWR | O_NOFOLLOW`（无 `O_CREAT`）打开，取得非阻塞 `flock(LOCK_EX | LOCK_NB)`（竞争持有者以 `FSTAB_LOCK_BUSY` 拒行），比较 `fstat(fd)` 与 `lstat(path)` 并记录内容 SHA-256。`verify_darwin_fstab_lock()` 跨 Phase 1→2 窗口复核 `(st_dev, st_ino)` 与内容摘要，因此带外 `vi :w` 或 `sed -i` 替换会以 `STORAGE_FENCE_UNPROVABLE` 拒行。

**外置 PostgreSQL 2PC 守卫。** `assert_no_managed_prepared_xacts()` 读取 `pg_prepared_xacts WHERE database = ANY($managed_dbs)`：受管库存在挂起的两阶段事务即让迁移预检以 `EXTERNAL_PG_PREPARED_XACTS_PRESENT` 拒行。由于作用域限定在受管库列表，同实例无关库 `B` 上的挂起事务正常放行且不受触碰。公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

#### Canonical `(3)-(5)`：`prepared` 状态、回滚 compose、停服屏障与组内 `rename`（DL-68）

**`prepared` 记录。** Class A 预检全部通过后，`run_phase1_freeze()` 经 `sync_manifest_durable` 写入冻结意图锚（`challenge_state: "cutover-frozen"`、`freeze_seq`、`freeze_intent.tx_id`），为同一代重签 `.mega2-authority.json`，并落盘 `0600` 的 `pre_freeze_state.json`。其 `services` 映射为每个受控服务携带标准 11 字段元组 `(service, existed, cid, image_ref, image_id, repo_digests, rollback_tag, rendered_compose_sha256, was_running, restart_policy, max_retry_count)`——从未存在的服务保留 `existed: false` 元组——并附完整 `external_pg_lock_state` 前像（`orig_managed_db_acl`、`orig_managed_db_settings` 等）、挂载组、bind 与端口。缺字段的元组以 `FREEZE_SERVICE_INCOMPLETE` 拒行。

**停服前打标与固定回滚 compose。** 每个 `existed == True` 的容器都用其记录的 `image_id` 打上 `mega2-rollback-migrate:<tx_id>-<service>` 标签；共享浮动 `:latest` 标签绝不写入或改指（若回滚标签本身是 `:latest` 即以 `SHARED_LATEST_MUTATION` 拒行）。随后写出 `0600` 的 `rollback-compose-<tx_id>.yml`，对每个已存在服务固定 `image: <rollback_tag>` 与 `pull_policy: never`——同样绝不 `:latest`。两者都严格发生在第一次 `docker stop` 之前。

**三字段屏障与单机制 `REVOKE CONNECT`。** 冻结按固定顺序对每个受管库执行一条 `REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC, <managed_roles>`，并重新读取 `has_database_privilege(..., 'CONNECT')` 证明全部受管角色均被封闭；随后复用三字段屏障（`docker update --restart=no` → `docker stop` → `docker inspect`）确认每个已存在服务 `running == false`、`restart_policy == "no"` 且 `status == "exited"`。

**组内 Phase 1 `rename`。** 按挂载组，`freeze_phase1_renames()` 把每个 bind 源重命名到同挂载点内的冻结兄弟路径 `.mega2-frozen-<tx_id>-<name>`。该重命名在组内原子完成，目标已存在即以 `FREEZE_RENAME_COLLISION` 拒行，挂载根里的 `.mega2-owner-<role>-<digest>.json` 归属标记是 bind 的兄弟文件，不在 bind 内部，重命名不触碰它，因此归属标记仍在（DL-143）。Phase 1 之后冻结目录保持可写：`chmod -R a-w` 封写刻意等待 `DL-74` 完成 PostgreSQL 导出之后再执行。公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

#### Phase 1 外置 PG 排空、隔离导库与延后的封写（DL-74）

`phase1_disable_and_dump()` 先证明作用域：`apply_order` 必须等于 `managed_dbs`，
维护库与无关库 `B` 被排除，任何仍在运行且没有完成停服屏障的容器在第一条语句之前以
`STOP_BARRIER_OPEN` 拒行。随后对每个受管库各执行一次
`REVOKE CONNECT ON DATABASE <db> FROM PUBLIC, <managed_roles>`，之后才执行唯一作用域排空
`pg_terminate_backend(pid)`，条件是 `datname = ANY(managed_dbs)`、
`usename = ANY(managed_roles)` 且 `pid <> pg_backend_pid()`。信号返回 `false` 或
`null`，或之后 `pg_stat_activity` 里仍有会话，均为 `EXTERNAL_PG_DRAIN_FAILED`。
`pg_prepared_xacts` 必须恰好返回一行计数；正数是
`EXTERNAL_PG_PREPARED_XACTS_PRESENT`，缺行不当作零。

无关库 `B` 不被这些语句命名，并始终保持存活探针可达。每个启用库（含 `views`）都以专用
`export_role` 在 `--network none` 的隔离容器里执行 `pg_dump -Fc`。内置 `PGDATA` 只读复制到
不相交的 `0700` 工作区；`pg_controldata` 必须恰好给出一个
`Database cluster state: shut down`（备机的 `shut down in recovery` 以
`PGDATA_NOT_CLEAN` 拒行），源树摘要在前后各取一次，变化即 `PGDATA_MUTATED`。

封写与 `qualified_metadata_family` 绑定属于下一张卡：`DL-144` 写
`pg-physical-identity.json`，然后执行 `chmod -R a-w`。在该卡完成之前冻结目录保持可写。
两个 CLI 门控保持关闭：`migrate export --intent=cutover` 为
`MIGRATE_CUTOVER_NOT_YET_ENABLED`，`--intent=drill` 为
`MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 为
`MIGRATE_UNFREEZE_NOT_YET_ENABLED`，退出码均为 78。

#### 冻结身份绑定与导后封写（DL-144）

`collect_freeze_pg_identity()` 对每个受管库各开一条连接，读取 `pg_control_system()` 以及
该数据库自己的绑定目录，而不是连接所在库的目录。`pg-physical-identity.json`（`0600`）
携带 `qualified_metadata_family`：数据库名、其 OID、真实表
`mst2_metadata_family_identity`、不可变触发器 `mst2_metadata_identity_immutable`，以及与
`has_mst2_physical_identity_binding` 必须一致的 `bound` 标志。缺块、数据库名不符、非整数
OID 或标志矛盾，均为 `PG_IDENTITY_QUALIFIED_FAMILY_MISSING`。

`export_identity_and_seal()` 只在全部导出完成之后执行；缺失或为空的导出以
`PG_EXPORT_FAILED` 拒行，冻结树保持可写。它先写身份文件，再由 `seal_frozen_groups()`
对每个重命名组执行 `chmod -R a-w`。封写使用 `os.lstat`，绝不跟随符号链接，因此指向组外
文件或悬空的链接都不会改动组外内容。原始模式在第一次 chmod 之前采集，并可写入
`pre_freeze_state.json`；返回的 `writable` 计数是重新读盘算出的，而不是写死为零。
`migrate unfreeze` 与两种导出门控保持关闭，退出码均为 78。

#### 持久 Stage 1+2 交付与 Stage 3 证明（DL-50）

`evaluate_persistent_systemd_mount()` 按完整 `D(unit)` 合并六层持久目录
（`/etc/systemd/system.control`、`/etc/systemd/system`、
`/etc/systemd/system.attached`、`/usr/local/lib/systemd/system`、
`/usr/lib/systemd/system`、`/lib/systemd/system`），并把所有 `/run/systemd/*`
排除在持久结论之外。已存在的单元片段，包括空文件或掩码，都会阻止回退到 `fstab`。
选出的 `What` 与 `Where` 必须可用，且 `Where` 必须等于请求的挂载点。行尾反斜杠把
`Options=` 续到下一行；未完成的续行被拒行。符号链接的 drop-in 目录、符号链接的
`.conf` 以及非目录的 drop-in 路径一律拒行，不会改选更低层。Class A 的
`scan_dropin_conflicts()` 被复用，因此 mega2 自己的 `99-mega2-freeze.conf`
且 `Options=ro` 不会被报成冲突。

Linux Stage 1 为每个受管挂载派生一个 systemd 单元。若持久单元片段已存在，
`stage1_linux_native()` 在系统 drop-in 目录写入 `99-mega2-freeze.conf`。其
`Options=` 值由六层持久目录自身的 `D(unit)` 求值合成，使用与 fstab 分支相同的
`_swap_ro_token()` 规则，因此已有的 `subvol=@data,noatime,nofail` 会与 `ro` 并存，
而 `rw` 绝不保留；绝不是硬编码的 `ro` 字面量。每个单元的归属与 drop-in 前像会在
发布之前写入 `pre_freeze_state.json`，drop-in 以原子方式发布：先在同目录临时文件中
完整写入（短写或写失败即报错），再同步、用 `os.replace` 改名，并再次同步目录。
新建 drop-in 目录时同步其父目录。任何 I/O 错误都不会截断现有文件，前像也始终可恢复。
`daemon-reload` 之后，`LoadState` 必须恰好为 `loaded`，`FragmentPath` 必须等于求值
所得片段，且安装的 drop-in 必须已出现在未经修改的求值结果中，之后才精确比对
`DropInPaths`。不再发出重挂前的 `Options` 请求。

否则 `stage1_linux_fstab()` 用 `O_NOFOLLOW` 与非阻塞 `flock` 锁住已有 fstab，在替换前把
受管原始行写入 `pre_freeze_state.json`，只替换 `rw`/`ro` 记号，并保留其余选项与原行尾。
他项目行，包括两条 swap 记录，保持不动。符号链接的 fstab 被拒行。混合计划会保留两个
分支的日志：native 与 fstab 的 `original_lines` 合并保存，不会被最后执行的分支覆盖。
`findmnt --fstab --verify` 之后，systemd 主机执行 `daemon-reload`，并对每个派生单元
对账 `DropInPaths`；剥掉 `/run/*` 后的持久路径集必须与 `matched_dropins` 完全相等。
实时 `Options` 只在该重挂时序之后读取。

Darwin Stage 1 要求每个组都完成 Phase 1，再次检查 `vifs`，取得 fstab 锁，只提交一次，
并校验全部计划卷。mega2 新建文件时写入 Apple `vifs(8)` 警告头：

```
#
# Warning - this file should only be modified with vifs(8)
#
# Failure to do so is unsupported and may be destructive.
#
```

`commit_fstab_once()` 暂存唯一的 `O_CREAT|O_EXCL|O_NOFOLLOW` 文件；已有 fstab 的提交
必须持有该锁。创建意图与暂存 inode 在写入第一个字节之前就已落盘，link 或 replace 完成
后也立即落盘，因此即使父目录同步失败也留有可恢复记录。新建表在发布前先归一化并校验：
`render_fstab()` 对每个受管行应用 `_swap_ro_token()`，所以 `rw,noauto` 的组绝不会以可写
状态发布。新文件的发布是单次 `os.link()` 链接暂存文件，随后 `os.unlink()` 删除该暂存文件；
若目标在此期间出现，则以 `FSTAB_CREATE_CONFLICT` 拒行，并且不会覆盖先到者。已有文件则
使用 `os.replace()`。replace 保留了此前的锁与 inode 复核，但它不是全局写屏障：未取得
mega2 fstab 锁的其他写者仍可能竞争，因此恢复时必须把日志中的创建身份与盘上表逐一比对。
`validate_committed_darwin_fstab()` 核对提交 inode，要求每个受管挂载点与 UUID 只有一行
明确的 `ro` 记录，然后执行两次 `F_FULLFSYNC`，并在任何退出路径关闭描述符。

`deliver_stages()` 要求该事务已持久化 Phase 1 记录，并在进入时把两个完成标志落盘清除，
而不只是内存中清除，因此重跑不会继承旧的 `stage2`/`complete`。每个阶段还必须给出明确
成功证据，包括每个分组结果；缺失或否定的结果与异常走同一失败路径。任何 Stage 1、
`DropInPaths` 或 Stage 2 失败，包括 `OSError` 与中断，都会落盘
`stage: "freezing_failed"` 并清除这些标志，同时删除旧的 `storage-fence-verified.json`。
Stage 2 重挂每个组并证明 `ST_RDONLY`；逻辑卷还要证明 `lv_attr` 与
`blockdev --getro == 1`；主机命令非零即拒行。`run_stage3()` 重读磁盘记录，要求同一事务
的 `stage == "stage2"` 且带有 `tx_id`，并拒绝 `freezing_failed` 记录。所需挂载集合由
持久化的 `mount_groups` 推导；调用方给出的组列表必须是已物化、非空、无重复的序列，
恰好覆盖该集合，且 `source`、`backend`、`unit_name` 与记录一致；迭代器、子集、空列表
与未知挂载一律拒行。Linux 上没有原生单元的挂载由盘上真实 `fstab_path` 行证明，而不是
合成的 `Options=ro` 字面量，且其 `What` 必须等于计划源；无 systemd 的 Linux 主机保留该
fstab 路径而不调用 `systemctl`。LVM 证据按持久化 Stage 2 明细中的确切挂载与 LV 索引，
复核只用只读的 `lvs`/`blockdev`；`lvchange` 只会在 Stage 2 执行。全部通过后才以 `0600`
签发 `storage-fence-verified.json`，`read_storage_fence_verified()` 会按 `tx_id` 绑定证明。

关闭后端的写侧证明使用进程 `smaps` 的 `VmFlags: mw`，以及不带 `-w` 的特权 `lsof`；
`ftxt` 或空 access 不算通过。该探针由 `DL-146` 交付。
`migrate export --intent=cutover` 为 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，
`--intent=drill` 为 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 为
`MIGRATE_UNFREEZE_NOT_YET_ENABLED`，退出码均为 78。

#### 解冻门控与加锁的 fstab 复原（DL-51）

`unfreeze_authority()` 在任何放行之前加载并校验清单。缺失、损坏或无效的清单，未知的
grant，以及不是显式 JSON `null` 的 `active_grant`，都以 `AUTHORITY_STATE_BLOCKED`
或 `MANIFEST_CORRUPT` 拒行。独立的写屏障总是先检查：挂起的目录同步标记报
`MANIFEST_DIR_SYNC_REQUIRED`，任何残留栅栏报 `RESIDUAL_FENCE_STATE`，两者都在任何
成功之前拒行，Class B 路径也不例外。authority root 只解析一次——优先调用方传入，
其次清单自身的 `authority_root`，最后是清单所在目录——因此省略该参数仍会检查记录。
Class B `freezing_failed` 记录只在 grant 为 null、authority root 与 project 一致、
记录中的 `deployment_id` 或 `generation` 一致、清单 challenge 状态为
`freezing_failed` 或 `cutover-frozen`，且事务在各处记录一致时才允许恢复：记录的
`tx_id` 必须等于清单 `freeze_intent` 的 `tx_id`，且记录的 `freeze_seq`、清单的
`freeze_seq` 与 `freeze_intent.freeze_seq` 必须完全相同。事务或序号冲突、过期记录以及
`migrated-out` 均为 `AUTHORITY_STATE_BLOCKED`。无法解析的 `pre_freeze_state.json` 报
带错误码的 `FREEZE_STATE_CORRUPT`。

`unfreeze_lvm_group_rw()` 读取 `lvs --noheadings -o lv_uuid,lv_attr`，不带调试用的
`-d`，并且 `blockdev --getro` 必须恰好返回一条、记号数符合预期的记录。读写分裂或
多记号的含糊答案被拒行。核对 `lv_uuid` 之后，只在逻辑卷仍为只读时执行
`lvchange --permission rw`，然后要求 `lv_attr` 可写且 `blockdev --getro == 0`。

`restore_fstab_host()` 在提供主机探针时复查 `vifs`，取得 `flock`，经持有的描述符读取，
在发布前锁住暂存 inode，在 `os.replace` 前立即复核旧身份，并在父目录同步完成前同时
持有两把锁。他项目条目、注释与逐行行尾都被保留。受管条目只在该行等于 Stage 1 实际
写出的完整行时才移除：有日志原始行时为
`original[0..2] + _swap_ro_token(original[3]) + original[4:]`，因此被改动的 dump/pass
字段一律拒行；无原始行时为追加的 `source mount type swapped-options` 行，接受记录的
选项或其 `ro` 替换形式，且 `fs_type` 省略或为 `auto` 时跳过类型比较。已有行上
`fs_type` 为 `auto` 时保留现有类型。已经等于记录原始行的内容保持不动，因此复原可
重复执行。每个受管挂载点在进入任一分支前即被登记，因此原始行与冻结行并存时会拒行而
不是发布两行。主机 `fstab` 缺失或受管冻结行缺失都报 `FSTAB_ENTRY_CONFLICT`，不会静默
返回空复原。原始行按字面挂载点和去掉尾斜杠后的挂载点查找。Apple `vifs` 警告头被保留，
只有剩余各行都属于该警告头时才删除文件。外来注释会阻止删除。`migrate unfreeze` 保持
`MIGRATE_UNFREEZE_NOT_YET_ENABLED`；`migrate export --intent=cutover` 为
`MIGRATE_CUTOVER_NOT_YET_ENABLED`，`--intent=drill` 为
`MIGRATE_EXPORT_NOT_YET_ENABLED`，退出码均为 78。

#### 五态 drop-in 卸除、remount,rw 与逆序复原（DL-92）

`cleanup_freeze_dropin()` 按每个 unit 与 drop-in 路径推进
`frozen → unlinking → unlinked → dir_synced → reloaded`。信任任何阶段之前，先完成
尚未落稳的冻结日志目录同步；同步仍失败则以 `STORAGE_FENCE_UNPROVABLE` 拒行，并且不
执行 `unlink`。下一阶段先写入候选副本，再经 `sync_manifest_durable` 提交。未见过的
unit 从 `frozen` 开始，不继承其他 unit 的 `reloaded` 阶段或冻结摘要。调用方 SHA 与
匹配身份上的持久摘要不一致时，以 `UNIT_DROPIN_CONFLICT` 拒行并保留文件。`frozen` 与
`unlinking` 态中，仍存在的 `99-mega2-freeze.conf` 必须仍哈希到已记录的 64 位十六进制
SHA。目录 `fsync` 的目标是已校验 drop-in 路径的父目录。`unlink` 之后无条件 `fsync`
该父目录。drop-in 再现，包括已经到达 `reloaded` 的续跑，都以 `UNIT_DROPIN_CONFLICT`
拒行。`daemon-reload` 与 `systemctl show -p DropInPaths` 都必须成功；reload 失败、
show 失败或路径仍被列出都拒行，并且不提交 `reloaded`。

`restore_unfrozen_mount_group()` 依次执行 drop-in 清理、证明 `ST_RDONLY == 0` 的
`remount,rw`、POSIX 复原与逆序重命名。冻结路径已消失且源路径已存在的完成项视为已经
复原：模式写回实时源路径，续跑时再次 `fsync` 父目录。bind 旁边的规范
`.mega2-owner-*` 标记留在挂载根。`migrate unfreeze` 保持
`MIGRATE_UNFREEZE_NOT_YET_ENABLED`，两种导出意图同样关闭。

#### Drop-in 卸除残留与父目录 `fsync` 拒行（DL-145）

目录 `fsync` 失败即拒行。unlink 之后的 `.d` 目录 `fsync` 是无条件执行的：一旦抛出
`OSError`，`safe_fsync_dir()` 把失败映射为 `STORAGE_FENCE_UNPROVABLE`，已持久化的
`dropin_unfreeze_phase` 停在 `unlinking`。上级目录目标是已校验 `.d` 目录的父目录。
调用方给出的 `systemd_dir` 若不是该父目录，则在 `unlink` 前以 `UNIT_DROPIN_CONFLICT`
拒行。随后使 `rmdir` 持久化的上级目录 `fsync` 使用同一拒行；该失败把阶段留在
`unlinked`，并且不执行 `systemctl`。下一次运行从已持久化的阶段继续。

零残留。`cleanup_freeze_dropin()` 在第一次阶段提交前，把
`dropin_dir_created_by_mega2` 记到该 unit 的日志上。`systemctl show -p DropInPaths`
成功后，用这次已核对的观察调用 `assert_dropin_residue_clear()`。续跑已处于
`reloaded` 的记录时重新执行 show，不复用已保存的 `dropin_paths_on_host`。show 必须
恰好返回一行 `DropInPaths=`；主机缺失、show 失败，或属性行残缺、重复，都以
`STORAGE_FENCE_UNPROVABLE` 拒行，不会把路径当成已经消失。`dropin_residue()` 统计四类
残留：mega2 自建且仍存在的空 `.d` 目录、从未 `fsync` 的上级 systemd 目录
（`systemd_dir_fsynced`）、缺失的 `daemon-reload`（阶段低于 `reloaded`），以及
`DropInPaths` 仍列出的已卸路径。空目录计数的归属来自该 unit 记录；该记录尚未保存时，
回退到匹配的顶层日志字段。预先存在的目录，或仍留有无关文件的目录，不计为空目录残留。
完整解冻后四项均为 `0`。任一计数非零时以 `UNIT_DROPIN_CONFLICT` 拒行。公共安装 CLI
仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出
`MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出
`MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出
`MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

#### Phase 1 外置 PostgreSQL 排空与隔离导出（DL-74）

**单机制封连与作用域踢除。** Phase 1 先对每个受管库执行一条 `REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC, <managed_roles>`（与冻结共用同一助手），并重新读取 `has_database_privilege(..., 'CONNECT')` 证明全部受管角色均被封闭。容器停闭后，`br.drain_external_pg_sessions()` 发出唯一作用域语句 `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = ANY($managed_dbs) AND pid <> pg_backend_pid() AND usename = ANY($managed_roles)`——绝不使用裸 `IN (...)` 库筛选——随后复核受管库 `pg_prepared_xacts == 0`；存在挂起的两阶段事务即以 `EXTERNAL_PG_PREPARED_XACTS_PRESENT` 终止停写。

**无关库 `B` 持续畅通。** 本阶段发出的每条语句都被 `assert_unrelated_database_untouched()` 扫描：点名 `B` 即 `EXTERNAL_PG_UNRELATED_TOUCHED` 拒行，`SELECT 1` 探针证明连接仍被应答，因此共享实例上的其他项目在排空与导出全程保持可写。维护库 `postgres` 永不属于受管库且不接收任何语句。

**经 `export_role` 的隔离 `pg_dump -Fc`。** 外置受管库（含 `views`）由 `--network none` 容器内的 `pg_dump -Fc` 导出：socket 目录只读挂载、导出目录只写挂载，并以最小特权 `export_role` 认证。内置 `PGDATA` 仅从 `0700` 冻结副本（`br.frozen_pgdata_copy`）经同一 `--network none` 路径导出，`pg_controldata` 必须报告集群为 `shut down`（否则 `PGDATA_NOT_CLEAN`），且导出前后比对源树摘要（任何变动即 `PGDATA_MUTATED`）。公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

#### 冻结物理标识与导后 `chmod -R a-w` 封写（DL-144）

**`pg-physical-identity.json` 中的 `qualified_metadata_family`。** `collect_freeze_pg_identity()` 读取 `pg_control_system()` 与逐库物理标识目录行，写出标准 `pg-physical-identity.json`（`0600`），并为每个数据库附加一个绑定块：`qualified_metadata_family` 记录数据库名、`database_oid`、`storage_route_metadata_family` 表、`mst2_metadata_family_identity_binding` 触发器与 `bound` 标志。缺少该块的文档以 `PG_IDENTITY_QUALIFIED_FAMILY_MISSING` 拒行，因此后续校验可以区分物理绑定库与纯逻辑还原。

**封存每个冻结组目录树。** 导库一旦落盘，`seal_frozen_groups()` 遍历每个被重命名的冻结组并清除全部写位（`chmod -R a-w`：目录去 `w`、文件置只读），同时先记录原始 POSIX 模式，供解冻路径精确复原（`result["modes"]`）。封存后在冻结树内写入会触发 `PermissionError`：Phase 1 导出静置期间本地写入无法穿透冻结快照。`pg-physical-identity.json` 落盘与封存由 `export_identity_and_seal()` 一并驱动。公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

#### Stage 1+2 持久化交付、Class B `freezing_failed` 与 Stage 3（DL-50）

**六层持久评估。** `evaluate_persistent_systemd_mount(mp, unit_name, fstab_entry=None)` 按文件名顺序合并六个持久 systemd 层与完整 `D(unit)` 家族的 drop-in，高优先级层对同名 drop-in 起遮蔽作用。`/run/systemd/*` 绝不参与持久评估：这些根被排除在合并之外，并单独报告为 `volatile_dropins`。只有 `persistent_where == mp` 且 `persistent_options` 含 `ro`、不含 `rw` 时，`persistent_mount_ro_proof()` 才接受该结果。

**`DropInPaths` 硬对账。** `systemctl daemon-reload` 之后，`reconcile_systemd_dropins()` 读取 `systemctl show -p DropInPaths <unit>`，剥掉全部 `/run/*` 路径，并要求剩余集合与 `matched_dropins` 逐项相等；任何失配即以 `STORAGE_FENCE_UNPROVABLE` 拒签。随后逐个读取 `/run` drop-in：凡改动 `[Mount]` `What`/`Where`/`Type`/`Options` 的同样拒签，仅含 `[Unit]` 的无害 drop-in 放行。

**Darwin 全组 Phase 1 后唯一一次 `fstab` 提交。** Darwin 上自有条目与保留的他项目行一次性提交：`commit_fstab_once()` 以唯一 `O_CREAT | O_EXCL | O_NOFOLLOW` 的 `0600` 临时文件暂存（绝不打开或截断固定 `.tmp`），对其 `F_FULLFSYNC`，取得非阻塞 `flock`，文件已存在时再复核持有的描述符，然后执行单次 `os.replace`（或建表时单次 `os.link` + `unlink` 并写入 Apple `vifs(8)` 警告头），再对父目录 `F_FULLFSYNC`。`validate_committed_darwin_fstab()` 核验路径仍为已提交 inode、每行均为合法 `fstab(5)` 语法（4–6 列）、自有条目全部 `ro` 且不含 `rw`（保留的他项目行仅做语法校验），随后执行双 `F_FULLFSYNC` 并放锁。

**Class B `freezing_failed`。** `deliver_stages()` 依次执行 Stage 1 与 Stage 2。任何失败——`findmnt --fstab --verify` 拒签、`DropInPaths` 失配、`remount,ro` 或 `lvchange` 失败——都会先经 `sync_manifest_durable` 持久化 `stage: "freezing_failed"` 与 `failed_stage` 再返回，因此崩溃不会丢失失败分类；Stage 1 失败绝不进入 Stage 2。

**Stage 2 证明与 Stage 3 门槛。** Stage 2 重挂每个组（`mount -o remount,ro` 或 `/sbin/mount -u -o rdonly`）并证明 `ST_RDONLY != 0`，执行 `lvchange --permission r` 并证明 `lv_attr` 为 `r` 且 `blockdev --getro == 1`。除非持久状态记录 Stage 2 已完成，Stage 3 拒绝运行；实时 systemd `Options` 非 `ro` 时同样拒绝；只有全部通过才签发 `0600` 的 `storage-fence-verified.json`（`storage_fence_verified: true`）。公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。模块适配器 `migrate_cli` 仍以 `MIGRATE_EXPORT_NOT_YET_ENABLED` 与 `MIGRATE_UNFREEZE_NOT_YET_ENABLED` 拒行同一关闭入口。

#### 无授权按组解冻：写权门控、共享 LVM 切换与宿主 `fstab` 复原（DL-51）

**写权门控。** `unfreeze_authority()` 调用 `inspect_local_write_authority(manifest, "migrate_unfreeze", read_only=True)`。只有 `active_grant` 为空的冻结态获准放行——已授出的 `cutover-frozen` 态（授权回执已签发）与 `clean` 态都以 `AUTHORITY_STATE_BLOCKED` 拒行，因此无授权解冻永不与已授出的授权竞争。Class B 的 `freezing_failed` 态获准（它是补偿回滚而非真正解冻）。公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

**共享 `unfreeze_lvm_group_rw`。** `unfreeze_lvm_group_rw()` 一并读取 `lvs --noheadings -o lv_uuid,lv_attr -d <lv>` 与 `blockdev --getro`：两者读数不一致（读写状态分裂读数）或记录的 `lv_uuid` 不匹配即 `STORAGE_FENCE_UNPROVABLE` 拒行。随后执行 `lvchange --permission rw`，重读 `lv_attr` 并立即证明可写位（`'w'`）与 `blockdev --getro == 0`。

**宿主 `fstab` 复原。** `restore_fstab_host()` 保留 `/etc/fstab` 或 `/private/etc/fstab` 中的每一条他项目行——其他项目条目与 Apple `vifs(8)` 警告头逐字节保留——只移除本次冻结自有的条目（按 `<source> <mount point>` 匹配）。复原以唯一 `O_CREAT | O_EXCL | O_NOFOLLOW` 的 `0600` 临时文件暂存，`F_FULLFSYNC` 后替换原文件并对父目录 `F_FULLFSYNC`；绝不打开或截断固定 `.tmp`。若外部条目使用了自有挂载点却来源不同，视为外部篡改，以 `FSTAB_ENTRY_CONFLICT` 拒行且绝不覆盖文件。若文件由 mega2 创建且已无其它条目，则删除文件并对父目录 `F_FULLFSYNC`。

#### 五态 `dropin_unfreeze_phase`、`remount,rw` 与逆序 POSIX/`rename` 复原（DL-92）

**五态持久推进与无条件 fsync。** `cleanup_freeze_dropin()` 按每个 unit 与 drop-in 路径依次推进 `frozen → unlinking → unlinked → dir_synced → reloaded`。日志以该稳定身份为键，因此一个挂载完成不会跳过下一个挂载。每次状态跃迁前，下一个 `dropin_unfreeze_phase` 先写入候选副本并经 `sync_manifest_durable` 落盘；只有写入成功后才发布到当前文档。日志写入失败时磁盘仍保持上一阶段，下一次运行先从磁盘重载再执行任何 `unlink`。未知阶段以 `UNIT_DROPIN_CONFLICT` 拒行。`frozen` 与 `unlinking` 态中，仍存在的 `99-mega2-freeze.conf` 必须带有已记录的 64 位十六进制 `frozen_unit_sha256` 且哈希仍一致；缺少 SHA 或失配即以 `UNIT_DROPIN_CONFLICT` 拒行并保留文件。目录 `fsync` 的目标是已校验 drop-in 路径的父目录；调用方给出的 `dropin_dir` 若不是该父目录，则在 `unlink` 前拒行。`unlinking` 态执行 `unlink`，且只要该父目录存在就无条件 `fsync`，包括文件已经消失的续跑。`unlinked` 态若文件再现则以 `UNIT_DROPIN_CONFLICT` 拒行，自建且为空的 `.d` 目录以 `rmdir` 删除，并对其父目录 `/etc/systemd/system` 无条件 `fsync`。`dir_synced` 态的 `systemctl daemon-reload` 与 `systemctl show -p DropInPaths` 都必须成功并给出可识别的 `DropInPaths=` 响应，且该响应不得再列出已卸文件。`show` 失败以 `STORAGE_FENCE_UNPROVABLE` 拒行，并且不提交 `reloaded`。`reloaded` 为终态。

**`remount,rw` 与 POSIX 位。** `restore_unfrozen_mount_group()` 按顺序执行各步，drop-in 证明或重新挂载证明失败时，在 `chmod` 或 `rename` 之前停止。冷启动规则清除后，`remount_group_rw()` 执行 `mount -o remount,rw <mp>`（Darwin 上为 `/sbin/mount -u -o rw`），重新挂载状态非零即拒行，并证明内核 `ST_RDONLY` 归零。`seal_frozen_groups()` 与 `restore_posix_modes()` 跳过符号链接并使用 `lstat`，因此链接不会改写其目标的模式。复原在记录路径缺失时拒行，并把每个已记录的非符号链接模式精确写回，包括不是 `0755` 的模式。

**逆序 `rename` 保留归属标记。** `restore_frozen_renames()` 先预检整组，再按逆序把每个冻结 bind 重命名回源路径。冻结路径已消失且源路径已存在的完成项视为已经复原。冻结路径缺失、恢复目标被占用，或已记录的 `.mega2-owner-*` 标记缺失，都在该次重命名前拒行。每次成功重命名后都对父目录 `fsync`。公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

#### 逆序 `apply_order` PG 复原与固定 `.Image` 重建（DL-78）

**先证明零写者。** `prepare_external_pg_restore()` 在任何写入前校验完整 `apply_order`。维护库 `postgres` 与无关库不得出现在该顺序中。随后以带引号标识符执行单机制 `REVOKE CONNECT ON DATABASE "<managed_db>" FROM PUBLIC, "<managed_roles>"`，要求每个受管角色都有完整且为否的 `has_database_privilege(..., 'CONNECT')` 行，并以 `datname = ANY($managed_dbs) AND usename = ANY($managed_roles) AND pid <> pg_backend_pid()` 排空会话。`pg_terminate_backend` 返回假即拒行，再按同一范围重读直到没有受管会话，并要求 `pg_prepared_xacts == 0`。排空绝不使用 `IN (...)`，因此无关库 `B` 的会话不在谓词内。

**逆序 `apply_order` 归还前像。** `restore_external_pg_state()` 逆序遍历 `apply_order`，只归还 `orig_managed_db_acl` 中记录的直接 `CONNECT` 受权者。NULL ACL 仅表示 PUBLIC；仅通过 PUBLIC 才能连接的角色不会获得新的直接授权。每个数据库之后回读 ACL，必须与该前像一致。`postgres` 从不被点名。设置 `unrelated_db` 时，复原以 `SELECT datname FROM pg_database WHERE datname = %s` 证明 `B` 仍可见，且任何复原语句点名 `B` 即拒行。

**从固定 rollback compose 重建 `.Image`。** `rebuild_frozen_services()` 只读取一次 `rollback-compose-<tx_id>.yml`，要求服务集合等于全部 `existed` 服务，且每个钉扎都是该服务冻结的 `rollback_tag` 并带 `pull_policy: never`。隐式标签、外来标签或 `:latest` 在 `docker tag` 前拒行。每个记录的 `image_id` 都在第一次 tag 或 compose 之前检查。本地镜像缺失以 `ROLLBACK_IMAGE_MISSING` 拒行，绝不拉取浮动标签。服务以 `docker compose -p <project> -f rollback-compose-<tx_id>.yml up --no-start --no-deps <service>` 重建。重建容器按 `<project>-<service>-1` 或记录的 cid 解析，其 `.Image` 必须等于记录的 `image_id`，否则 `ROLLBACK_IMAGE_DRIFT`。重启策略与 `docker start` 使用同一容器身份。共享 `:latest` 标签绝不改写。公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

#### 逆 `apply_order` 的 PG 归还与固定 `.Image` 重建（DL-78）

**准备：先证明零写者。** `prepare_external_pg_restore()` 对每个受管库重申单机制 `REVOKE CONNECT ON DATABASE <managed_db> FROM PUBLIC, <managed_roles>`，重新读取 `has_database_privilege(..., 'CONNECT')` 证明全部受管角色均被封闭，执行作用域 `pg_terminate_backend` 排空，并要求受管库 `pg_prepared_xacts == 0`（否则 `EXTERNAL_PG_PREPARED_XACTS_PRESENT`），方归还前像。

**逆 `apply_order` 归还前像。** `restore_external_pg_state()` 逆序遍历 `apply_order`，逐库按冻结前像（`public_connect`、`role_connect`、`orig_managed_db_acl`）恢复 `PUBLIC` 与每个受管角色的 `CONNECT` 授权。维护库 `postgres` 一律跳过且每条生成的语句都核对其名称，因此其 ACL 永不被写；传入 `unrelated_db` 时，实时探针证明无关库 `B` 全程可达且从未被归还语句点名。

**按固定回滚 compose 重建 `.Image`。** `rebuild_frozen_services()` 读取 `rollback-compose-<tx_id>.yml`，遇到固定 `:latest` 的文件即 `SHARED_LATEST_MUTATION` 拒行；对每个曾存在的服务要求记录的本地 `image_id` 仍在：镜像缺失即以 `ROLLBACK_IMAGE_MISSING` 拒行并给出 `repo@sha256:` 拉取提示，绝不拉取浮动标签。缺失的回滚标签由记录的 `image_id` 就地补打，服务以 `docker compose -p <project> -f rollback-compose-<tx_id>.yml up --no-start --no-deps <service>` 重建，且重建容器的 `.Image` 必须等于记录的 `image_id`（否则 `ROLLBACK_IMAGE_DRIFT`）。`restore_frozen_services()` 随后恢复每个 `restart_policy`，并且只启动快照记录 `was_running == True` 的服务；共享 `:latest` 标签永不被改写。公共安装 CLI 仍关闭：参数解析之后，`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`。

#### `pinned-images` 刷新、代际 `+ 1` / Class B `+ 0`、残留清理与开放的解冻 CLI（DL-93）

**只刷新专有活动标签。** `refresh_pinned_after_unfreeze()` 仅把 `mega2-active/<project>/<service>:current` 重指到各复原的 `image_id`，并写出 `$AUTHORITY_ROOT/pinned-images-override.yml`（`0600`，每个服务固定 `image:` 与 `pull_policy: never`）。空的或 `:latest` 的镜像 ID 以 `SHARED_LATEST_MUTATION` 拒行；解冻全程绝不改写共享浮动 `:latest` 标签。

**代际 `+ 1` 与 Class B `+ 0`。** 手动无授权 `migrate unfreeze` 经 `commit_unfreeze_generation()` 完结：`sync_manifest_durable` 写出的权威清单 `generation + 1`、`challenge_state: "clean"` 且清空 `freeze_intent`，从而作废任何未获签发回执的冻结包。Class B 补偿回滚（`freezing_failed` 态）提交同样的洁净状态但 `generation` 不变（`+ 0`），因此失败的冻结绝不消耗代际。

**先做归还屏障，再写回 ACL 前像。** `run_unfreeze()` 在写回任何 `CONNECT` 授权之前重申 DL-78 归还屏障：`prepare_external_pg_restore()` 再次执行 `REVOKE CONNECT`，以 `datname = ANY(%s)`、`usename = ANY(%s)` 与 `pid <> pg_backend_pid()` 排空，并要求 `pg_prepared_xacts == 0`。随后 `restore_external_pg_state()` 才逆序遍历 `apply_order`。仍能连接的角色以 `EXTERNAL_PG_CONNECT_STILL_OPEN` 拒行，且 `generation` 保持不变。

**零冻结残留。** `cleanup_freeze_residue()` 删除 `pre_freeze_state.json`、`rollback-compose-<tx_id>.yml`、冻结证明 `storage-fence-verified.json` 以及全部回滚标签（`docker image rm`）。每次 unlink 之后都对父目录 `fsync`；`fsync` 失败以 `STORAGE_FENCE_UNPROVABLE` 拒行。遇到 `BaseException` 时仍先 `fsync` 权威根目录再向上抛出。解冻完成后 `count_freeze_residue()` 四项计数均为零。

**模块适配器开放，公共安装 CLI 仍关闭。** 本卡打开非撤销型模块入口：`MIGRATE_UNFREEZE_CLI_OPEN` 翻为真，`migrate_gate_state()["migrate unfreeze"]` 为真，`migrate_cli` 分派至 `unfreeze_command`。未接入驱动时该适配器应答 `MIGRATE_DRIVERS_REQUIRED`。`migrate unfreeze --revoke-receipt` 仍应答 `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`，`migrate export` 维持 `MIGRATE_EXPORT_NOT_YET_ENABLED`。公共安装 CLI 在参数解析之后仍关闭：`migrate export --intent=cutover` 以退出码 78 输出 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate export --intent=drill` 以退出码 78 输出 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`migrate unfreeze` 以退出码 78 输出 `MIGRATE_UNFREEZE_NOT_YET_ENABLED`，`migrate unfreeze --revoke-receipt` 以退出码 78 输出 `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`。

## migrate export 外置 PostgreSQL 冻结探针（DL-66）

`external_pg_freeze_probes()` 是库函数。本卡不开放公共导出 CLI，也不把该函数接入该命令。参数解析之后，公共安装入口对 `migrate export --intent=drill` 以退出码 78 应答 `MIGRATE_EXPORT_NOT_YET_ENABLED`，对 `migrate export --intent=cutover` 以退出码 78 应答 `MIGRATE_CUTOVER_NOT_YET_ENABLED`。模块适配器 `migrate_cli` 对两个仍关闭的导出意图都以退出码 2 应答 `MIGRATE_EXPORT_NOT_YET_ENABLED`。该函数只有在下列探针全部执行后才会报告成功。

三路探针彼此独立。只读事务只说明该探针会话拒绝了写入，它本身并不证明 `REVOKE CONNECT` 已经冻结数据库。

- 统计窗口：实例上存在 `views` 时，受管集合必须包含 `views`。每次采样先调用 `pg_stat_clear_snapshot()`，再读取每个受管库的 `tup_inserted`、`tup_updated`、`tup_deleted` 与 `stats_reset`。只有观察时钟相对 t0 至少前进 1 秒后才取 t1。辅助函数通过可注入的 `sleep` 等待剩余时间。调用方若已采过 t0，可同时传入 `counters_before` 与 `counters_before_at`。任一 `tup_*` 变动，包括仅 `views` 变动或仅单个计数字段变动，以及任何 `stats_reset` 变化，都是 `EXTERNAL_PG_FREEZE_ACTIVITY`。窗口没有前进则是 `EXTERNAL_PG_STATS_WINDOW_UNPROVEN`。
- 只读通道：每个受管库各开一个新会话，`current_database()` 必须吻合，然后 `BEGIN TRANSACTION READ ONLY`。`INSERT` 的目标是已存在的目录表 `pg_catalog.pg_database`，它和 `CREATE TEMP TABLE` 都必须以 SQLSTATE `25006` 失败。缺表等其他错误是 `EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN`。语句成功则是 `EXTERNAL_PG_READONLY_CHANNEL_WRITABLE`。会话随后关闭。
- 业务 DSN：`business_connect(role, database)` 与受管的 `business_dsn_role` 都是必填。该角色必须是受管业务登录之一。连接器必须在建立连接时失败。只有连接阶段的 SQLSTATE `42501` 才算 `REVOKE CONNECT`。返回了会话、登录后的权限错误、超时或其他 SQLSTATE，都是 `EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN`。每个受管库都要测。
- 无关库 `B`：`unrelated_connect()` 必须返回新会话。`B` 不得是受管库，`current_database()` 必须等于 `B`，且会话身份（`inet_server_addr`、`inet_server_port`、`pg_postmaster_start_time`）必须与受管实例一致。探针创建 `pg_temp.mega2_freeze_live`，读回写入的 token，并且只删除该临时表。`CREATE` 失败时不得删除同名永久表。统计窗口之后再用新连接重复同一证明。复用会话是 `EXTERNAL_PG_UNRELATED_DB_REUSED_SESSION`。外部实例是 `EXTERNAL_PG_UNRELATED_DB_INSTANCE_MISMATCH`。读回丢失是 `EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED`。
- 预备事务：在探针之前和收尾时，都按受管集合（含 `views`）读取 `pg_prepared_xacts`。结果缺失是 `EXTERNAL_PG_PREPARED_XACTS_UNPROVEN`。出现真实行是 `EXTERNAL_PG_PREPARED_XACTS_PRESENT`。
- 角色属性：查询选出 `r.rolname`、`d.datname`、`r.rolsuper` 与 `CONNECT`。每个受管角色与数据库的组合都必须出现。缺行、`rolsuper` 为真或 `CONNECT` 为真，都是 `EXTERNAL_PG_ROLE_ATTRIBUTES`。

驱动契约：统计与目录查询走受管连接；`connect_database(name)` 打开一个受管会话；`business_connect` 在会话建立前以 `sqlstate` 或 `pgcode` 失败；`unrelated_connect` 在 `B` 上打开新会话。缺少这些属性的异常不能证明 `REVOKE CONNECT`，也不能证明只读拒绝。

## 跨存储静默哨兵与 Salted__ 行为探针（DL-119）

`cross_storage_silence_probes()` 是库函数，公共 `migrate export` 仍返回
`MIGRATE_EXPORT_NOT_YET_ENABLED`。Redis 与 RustFS 必须已经持有哨兵 `W`。
写探针尝试写入不同的值 `P`，而不是把 `W` 再写一遍，这样即使驱动先落盘再报
拒绝也能被发现。Redis 写只有在类型化驱动码 `READONLY`，或消息以
空白分隔后的首个词为 `READONLY` 时，才算冻结拒写。RustFS 写只有在类型化驱动码
`AccessDenied`，或消息以空白分隔后的首个词为 `AccessDenied` 时，才算冻结拒写。
`ST_RDONLY` 打开只有在 `OSError` 的 errno 为 `EROFS`/`EACCES`/`EPERM`
时，才算冻结拒写。传输失败，包括 `TimeoutError`、连接错误和 `EMFILE`，
一律是 `STORAGE_SILENCE_UNPROVEN`，即使消息或路径含有 `read-only` 或
`frozen`。传输失败先于任何驱动码解释被判定，因此即使 `EMFILE`、
`ENFILE`、`ENETDOWN`、`EAGAIN` 或 `TimeoutError` 仍带有 `READONLY` 或
`AccessDenied` 码，也一律是 `STORAGE_SILENCE_UNPROVEN`。类型化驱动码不一致
时绝不回退到消息匹配，`READONLY_UNKNOWN` 这类前缀相似文本不算拒写。
没有 errno 的 `PermissionError` 不算文件系统拒绝。

每个已配置的 Redis 快照、RustFS 快照和 `ST_RDONLY` 哨兵，都在第一次写
尝试之前采集独立基线。每个探针之后都要复核全部基线，包括哨兵 `W` 和只读
标志。快照值经过无损归一化，并按保留类型的摘要比对，因此即使 Python 中
`True == 1`，后续存储把 `1` 改成 `True` 仍会被发现；二进制哨兵 `W` 与文本哨兵
一致归一化，不再按 `repr()` 比较。后续探针不能掩盖先前存储或挂载上的变化。

`ST_RDONLY` 哨兵必须恰好是单字节 `W`；`echo W >` 写入的是 `W\n`，会以
`STORAGE_SENTINEL_MISSING` 拒绝。哨兵还必须是与挂载组同一文件系统上的非符号链接普通文件
（`st_dev` 一致）。探针先用 `lstat` 加禁止跟随符号链接的目录打开钉住挂载根，
再以相对已钉住父目录的方式只读打开哨兵（`O_NOFOLLOW`，并与 `lstat` 核对身份），
同时检查挂载根和哨兵自身的 `statvfs` 是否为 `ST_RDONLY`。随后写探针只尝试一次
`O_WRONLY|O_APPEND|O_NOFOLLOW` 打开，之后再做一次只读打开。每个检查点都复核挂载根
身份与类型、包含关系、哨兵文件身份、标志和 `W`，因此即使同一个 `W` 仍可读，
被改名并换成符号链接的挂载组也会被拒绝。嵌套可写挂载、符号链接、目录或组外路径都会被拒绝。文件缺失是
`STORAGE_SENTINEL_MISSING`。

`Salted__` 行为探针从不解析 OpenSSL 或 LibreSSL 的版本字符串。它用本机
真实的 `openssl enc -aes-256-cbc -pbkdf2 -iter 1 -md sha256 -S <8 字节盐>`
加密固定的 16 字节向量 `0123456789abcdef`，并检查响应的前 16 字节。
随后按对应的 `openssl enc -d` 形式解密补头后的流——只有本机输出裸密文时才带
`-S`——并要求精确还原同一个 16 字节明文，因此加密可用但解密拒绝该形式的二进制
不能通过探针。OpenSSL 1.1.1 与 LibreSSL 会写出 `Salted__` 加 8 字节盐；OpenSSL 3 与 4
写出裸密文。盐必须恰好 8 字节。完整的 AES-256-CBC 响应是 32 字节正文，
可以是裸流，也可以跟在已核验的 16 字节 `Salted__` 头之后。截断输出、缺少
`openssl`、超时和非零退出都是 `SALTED_PROBE_FAILED`。头中的盐与 `-S`
不一致是 `SALTED_PROBE_HEADER_MISMATCH`。

探针看到头时，加密侧先剥头再保留原始密文，解密侧补回 `Salted__` 加载荷
盐。探针看到裸流时，两个方向都原样使用这些字节。`strip_salted_header`
核对调用方给出的载荷盐，而不是校准盐，并拒绝缺失魔数或缺失载荷盐。
`restore_salted_header` 在裸流与带头两条路径上都拒绝不是 8 字节缓冲区的盐，
绝不把整数当作字节数。

## 包分帧、payload MAC 与授权私钥文件（DL-110）

本卡公共 `migrate export` 仍关闭，返回
`MIGRATE_EXPORT_NOT_YET_ENABLED`。下列辅助函数只作为库使用。

`ed25519_stdlib.py` 是纯 Python 的 RFC 8032 Ed25519 实现。它从 32 字节
种子导出公钥，在没有 `openssl ed25519` 子命令时也能签名和验签，并拒绝
`S >= L`、小阶点和不规范编码。`source_grant_key_sha256` 是对原始 32 字节
公钥做 SHA-256，而不是对 PEM 文本做哈希。

主密钥拆分固定为对 16 字节 `master_salt` 做 `600,000` 轮
`PBKDF2-HMAC-SHA256`，得到 32 字节 `K_enc` 和 32 字节 `K_mac`。
`kdf_iters` 不是 `600000` 的包是 `KDF_ITERS_PINNED`。

`openssl enc -aes-256-cbc -pbkdf2 -iter 1 -md sha256 -S <enc_salt>` 只通过
`-pass fd:` 接收口令。管道里恰好是 `K_enc.hex().encode("ascii")`：64 个
小写 ASCII 十六进制字符加一个 LF。`K_enc` 与 `K_mac` 都不出现在 argv
上，`K_mac` 也从不写入该管道。只改这一行的最后一个十六进制字符，密文就会
改变。

规范头 JSON 排除 `final_snapshot_sha256` 与 `mac_hex`。非自指引摘要是
`final_snapshot_sha256 = SHA-256(u32be(len(hdr)) || hdr || master_salt || enc_salt || raw_ciphertext)`。
不匹配是 `BUNDLE_SNAPSHOT_MISMATCH`，并在解密前检查。

`payload_mac = HMAC-SHA256(K_mac, b"mega2-payload-v1\x00" || plaintext_tar_stream)`。
外层标签是
`mac_hex = HMAC-SHA256(K_mac, u32be(len(hdr)) || hdr || master_salt || enc_salt || raw_ciphertext || bytes.fromhex(final_snapshot_sha256))`。
错误口令在解密前就被该外层 HMAC 拒绝。单字节篡改也会失败。错误密钥时
OpenSSL `-S` 仍可能以退出码 0 返回垃圾明文，因此解密后、返回明文前必须
核验 `payload_mac`。

`seal_bundle` 用本包自己的 `enc_salt` 做 DL-119 的前 16 字节行为探针，判断
openssl 是否写出 `Salted__`，从不解析版本字符串。随后
`strip_salted_header` 核对同一盐。只有探针看到头时，解密侧才补回头。

流水线是流式的，内存占用保持常量。`seal_bundle_to_file` 与
`open_bundle_to_file` 接收文件路径：openssl 读写真实文件描述符，
`final_snapshot_sha256`、`mac_hex` 与 `payload_mac` 按 1 MiB 分块增量更新，
解密后的明文写入 `0600` 暂存文件，并在交付前核验其 `payload_mac`。载荷从
2 MiB 增长到 64 MiB 时峰值 RSS 保持平稳。字节进字节出的 `seal_bundle` /
`open_bundle` 签名保留，内部走同一条流式流水线，因此只有返回的密文或明文
本身被缓冲。

授权私钥写在 `0700` 的权威目录下。写入方创建同目录 `O_EXCL` 临时文件，
写完全部内容并 `fsync`，再用 `os.link` 发布，且绝不替换已有密钥。仍有进度
的连续短写会写完；返回零字节的写入是 `GRANT_KEY_WRITE_SHORT`。只有本次调用
自己创建的临时名字才会被删除：独占打开失败时，已存在的最终密钥或已存在的
临时名字都保持不动。删除发生在链接之后，且之后会对目录 `fsync`，因此持久
顺序是链接、删除、再同步父目录，不会残留第二个 `0600` 密钥名字。清理失败是
`GRANT_KEY_CLEANUP_FAILED`，并携带发布状态。`load_grant_key` 以
`O_NOFOLLOW|O_NONBLOCK` 打开最终名字一次，因此 FIFO 不会阻塞类型检查，
用 `fstat` 确认它是普通 `0600` 文件，并读取该描述符。符号链接、FIFO、非普通文件，
或模式不是 `0700` 的目录，都会被拒绝。`decode_grant_private_key` 对非 ASCII 字节、
非十六进制字符和大写十六进制都报 `GRANT_KEY_FORMAT`。

## 受控口令输入、SIGTERM 擦除与一致演练源（DL-72）

- 彻底移除 `--unencrypted`。公共安装器与 `parse_migrate_args` 以 `UNENCRYPTED_REMOVED` 拒绝，退出码 2，且不回显被拒绝的参数。
- 交互口令只从 TTY 读入。先安装信号处理器，再关闭回显。若处理器注册失败，以 `PASSPHRASE_TTY_REQUIRED` 拒绝，且不会把回显留在关闭状态。没有控制终端、不是 TTY、或无法关闭回显，同样拒绝。绝不回退到标准输入。即使恢复终端失败，也会恢复先前的信号处理器。
- `--passphrase-file` 只接受普通 `0600` 文件。符号链接、目录、缺失路径或其他模式都是 `PASSPHRASE_FILE_PERMISSIONS`。模式、类型和符号链接检查发生在读取之前。`--passphrase-fd` 接受数字描述符。畸形描述符是 `PASSPHRASE_FD_INVALID`，且不回显所给的值。文件与 fd 使用同一行规则：取第一个换行之前的字节，并去掉一个末尾回车。读取有上限。
- shell 不用 `cat` 读取口令文件，不读取口令描述符，也不导出 `MEGA2_MIGRATE_PASSPHRASE`。在 events 分发或任何其他 Python 子进程之前，`migrate export` 拒绝 `--passphrase`、`--passphrase=...`、缺失的来源值、非数字 fd，以及同时给出的两个来源。随后从 argv 去掉 `--passphrase-file` 与 `--passphrase-fd`，只把路径或 fd 编号放进 `MEGA2_MIGRATE_PASSPHRASE_FILE` 或 `MEGA2_MIGRATE_PASSPHRASE_FD`。Python 校验该交接，然后去掉这些环境名。子进程 argv 不含口令、来源路径、`--passphrase-file` 或 `--passphrase-fd`。
- 诊断和审计记录都不包含口令、派生密钥或口令长度。审计记录只保存来源名和 `redacted: true`。
- 每次导出独占一个 `0700` 暂存目录。清理只删除该目录。`SIGTERM`（退出码 143）、`SIGINT`（130）与 `SIGHUP`（129）会擦除该次尝试，并在恢复 echo 和先前处理器后退出。封装失败后，该次尝试的明文残留为 0。
- 内部来源检查与公共门控分开。未传 `--from-backup` 且未传 `--quiesce-briefly` 的裸演练导出，在辅助函数层报 `DRILL_CONSISTENT_SOURCE_REQUIRED`。本快照公共导出仍关闭时，合法的 `0600` 文件或已打开的描述符会先被校验，然后 `migrate export --intent=drill` 以退出码 78 返回 `MIGRATE_EXPORT_NOT_YET_ENABLED`，`--intent=cutover` 以退出码 78 返回 `MIGRATE_CUTOVER_NOT_YET_ENABLED`。非法的 `0644` 文件在该关闭门控之前以退出码 2 返回 `PASSPHRASE_FILE_PERMISSIONS`。`migrate unfreeze` 以退出码 2 返回 `MIGRATE_DRIVERS_REQUIRED`。`migrate unfreeze --revoke-receipt` 以退出码 78 返回 `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`。`restore --confirm-destroy` 以退出码 2 返回 `RESTORE_ARCHIVE_MISSING`。`update --check` 打印 `UPDATE_CHECK_READONLY` 并退出 0。裸 `update` 以退出码 2 返回 `UPDATE_PRECHECK_FAILED`。仍关闭的兄弟 migrate 路由保持退出码 78 及其原有 `*_NOT_YET_ENABLED` 代码。
- 信任边界：外层 MAC 只能证明该包由同一密钥和同一口令密封，不能发现用同一密钥和同一口令生成的另一份合法包被替换。导入前应独立核对本应使用的快照身份、代际和部署标识。切主导出、授权、撤销和导入保持关闭。

## 演练导包身份、尾部 2PC 与跨代际守卫（DL-114）

- 演练导出把 `pg-physical-identity.json` 封进归档。每个受管库都带
  `qualified_metadata_family` 绑定且 `bound: true`。缺失或未绑定时报
  `PG_IDENTITY_QUALIFIED_FAMILY_MISSING`。
- 最后一次读取来源之后、以及报告成功之前，导出复核受管库
  `pg_prepared_xacts == 0`。仍有预备事务时报
  `EXTERNAL_PG_PREPARED_XACTS_PRESENT`，且不发布任何文件。
- `--from-backup` 只接受经生产者索引 `manifest.json` 校验通过的
  `bundle_kind=backup` 归档。写出任何文件之前核验成员摘要、项目、已绑定身份、
  彼此独立的 `pg_generation` 与 `storage_generation`，以及
  `prepared_xacts == 0`。损坏、截断、符号链接或只有清单的归档报
  `DRILL_BACKUP_INVALID`。异项目报 `DRILL_BACKUP_PROJECT_MISMATCH`。
  同项目且校验通过的归档产出 `bundle_kind="drill"`，密封载荷来自该归档，
  而不是调用方另给的无关缓冲。
- `--quiesce-briefly` 记录 PG、Redis 与 RustFS 哨兵，取得快照，并在每次中止时
  复原这些哨兵。哨兵变化报 `DRILL_STORAGE_SENTINEL_CHANGED`。失败后导出目录
  不留下新文件。
- 同项目撕裂快照（`PG=N` 对 `RustFS=N-1`）或缺少代际证据时报
  `DRILL_CROSS_GENERATION_MISMATCH`。头部代际取自已核验证据。拒绝后导出目录
  保持不变。
- 本卡只开放 `migrate export --intent=drill`。裸演练调用返回
  `DRILL_CONSISTENT_SOURCE_REQUIRED`，绝不返回
  `MIGRATE_EXPORT_NOT_YET_ENABLED`。`--intent=cutover` 返回
  `MIGRATE_CUTOVER_NOT_YET_ENABLED`，直至 `DL-154`。元数据上限与快照大小分开；
  密文不以 32 MiB 为上限。
- 信任边界：外层 MAC 只能证明该演练包由同一密钥和同一口令密封，不能发现用
  同一密钥和同一口令生成的另一份合法包被替换。导入前应独立核对本应使用的
  快照身份、代际和部署标识。

## authorize-cutover 的 Ed25519 授权回执与跨状态根锁死（DL-36）

- 任何写入之前，`authorize-cutover` 调用
  `inspect_local_write_authority(manifest, "migrate_authorize_cutover",
  read_only=True)`，并要求规范路径 `deployment-manifest.json`。检查过程不写盘。
  Docker 锚缺失，或锚指向另一个权威根时，报 `AUTHORITY_CONFLICT`。残留围栏报
  `RESIDUAL_FENCE_STATE`。新权威根的接管仍由
  `commit_local_write_authority_adoption` 完成，不属于签发授权。
- `(DaemonID, project)` 双锁 `mega2-lock-<project>.lock` 与
  `mega2-auth-<project>.lock` 从第一次读取清单起，一直持有到回执落盘，覆盖
  每一个候选 `$XDG` / `$HOME` / `MEGA2_DEPLOY_DIR` 状态根以及签发所用的权威根。
  锁描述符在 `flock` 或 `fsync` 之前登记，获取失败时会释放。
- `drill` 包报 `GRANT_BUNDLE_KIND`。载荷中的 `source_deployment_id`、
  `source_generation` 与 `freeze_seq` 必须与冻结清单一致，
  `final_snapshot_sha256` 必须与切主包一致。提交或复用回执之前，模块复核
  `0600` 的 `pre_freeze_state.json`（项目、冻结序号、事务标识、已完成的第 2
  阶段、PostgreSQL 锁前像与挂载组）以及 `0600` 的
  `storage-fence-verified.json`（`frozen` 与 `storage_fence_verified`）。
  冷持久证明缺失或不一致时报 `GRANT_COLD_PROOF_REQUIRED`。
- 签名密钥必须已以 `0600` 存在。本卡不创建该密钥。密钥缺失时报
  `GRANT_KEY_MISSING`，源端保持 `cutover-frozen`。`O_EXCL` 惰性建钥由
  `DL-146` 交付。
- 清单先经 `sync_manifest_durable` 提交 `active_grant` 并进入
  `migrated-out`。只有这次持久写被证明之后，模块才用 `ed25519_stdlib.py`
  在域 `mega2-cutover-grant-v1` 下签署 10 字段规范载荷
  `(source_deployment_id, source_generation, grant_tx_id, target_id,
  target_challenge, revoke_commit, freeze_seq, final_snapshot_sha256,
  issued_at_utc, expires_at_utc)`，并以 `0600` 写出
  `cutover-grant-receipt.json`。Darwin 持久化使用 `F_FULLFSYNC`，完整同步失败后
  不回退到普通 `fsync`。文件同步、`F_FULLFSYNC` 或目录同步失败时，恢复先前的
  清单字节，源端保持冻结，且不签发回执。
- 同一 10 元组幂等。复用时先用本机固定密钥验证回执，再把每个签名字段与
  `active_grant` 比较，并重新证明文件与目录持久性。不同的 `revoke_commit`
  或其他签名字段报 `GRANT_CONFLICT`。过期回执报 `GRANT_EXPIRED`，不会续期。
  清单提交之后若进程崩溃，重试沿用已记录的 `issued_at_utc` 与
  `expires_at_utc`，不延长有效期。更早代际留下的回执保持 `GRANT_CONFLICT`，
  直到 `DL-52` 在撤销解冻时清除。
- `active_grant` 提交后，同一权威根上的普通写入返回
  `AUTHORITY_STATE_BLOCKED`。同一项目的另一个候选状态根在该授权仍在时也返回
  `AUTHORITY_STATE_BLOCKED`。另一个根若已有 Docker 锚、却没有
  `deployment-manifest.json` 或接管意图，返回 `AUTHORITY_CONFLICT`。锁记录在
  清单中，冷重启后仍然有效。
- `migrate authorize-cutover` 在 `DL-154` 之前保持
  `MIGRATE_CUTOVER_NOT_YET_ENABLED`。`migrate import --intent=drill` 与
  `migrate drill-cleanup` 保持 `MIGRATE_DRILL_NOT_YET_ENABLED`。
  `migrate unfreeze --revoke-receipt` 保持
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`。

## show-grant-pubkey 的 O_EXCL 惰性建钥与授权前证明（DL-146）

- 模块入口 `migrate_cli(["show-grant-pubkey", "--dry-run"])` 与
  `dl_migrate_show_grant_pubkey --dry-run` 不写盘：密钥路径、权威根和每个候选
  锁根都保持原样。本快照里公开命令
  `./deploy-local.sh migrate show-grant-pubkey` 仍返回 `UNKNOWN_SUBCOMMAND`。
- 不带 `--dry-run` 时，只有在持有 `(DaemonID, project)` 双锁期间才会创建缺失
  的密钥。临时文件以 `os.O_CREAT | os.O_EXCL | os.O_WRONLY` 打开，完整写入并
  `fsync`，再用 `os.link` 发布。已有密钥不会被覆盖。新密钥权限为 `0600`。
  写入长度为 0 时报 `GRANT_KEY_WRITE_SHORT`。任何失败都会删除临时文件，重试
  可以建成密钥。
- `authorize-cutover` 仅在六项证明都存在且为真时签发：Stage 2 完成、Stage 3
  的 `storage_fence_verified` 与 `frozen`、`D(unit)` 的 live options 含 `ro`
  且不含 `rw`、外置 Redis 与 RustFS 的 `t0 -> t1`、`pg_controldata`，以及冻结
  清单树摘要。证明缺失报 `GRANT_PRECONDITION_MISSING`，证明失败报
  `GRANT_PRECONDITION_FAILED`。两条路径都不签发回执。
- 源端 `smaps` 证据必须给出每个源映射及其 `VmFlags`。证据为空或映射缺少
  `VmFlags` 时报 `SOURCE_SMAPS_UNPROVEN`。源映射的 `VmFlags` 含 `mw` 时报
  `SOURCE_WRITABLE_MAPPING`。无关映射不参与判定。
- Darwin `lsof -n -P -F ftpan` 必须在同一条文件记录上同时给出 `ftxt` 与源路径
  或其子路径。`ftxt` 落在另一个文件或另一个进程时报
  `DARWIN_LSOF_FTXT_MISSING`。
- `commit_fstab_once` 与 `stage1_linux_fstab` 在替换前复核 fstab 的 inode 与
  摘要。`vi` 替换报 `FSTAB_ENTRY_CONFLICT`，外部文件保持原字节。创建时
  `os.link` 遇到 `EEXIST` 报 `FSTAB_CREATE_CONFLICT`，不覆盖先到的文件。
  `restore_fstab_host` 在替换或删除前使用同一套身份复核。
- 只读检查仍是
  `inspect_local_write_authority(manifest, "migrate_authorize_cutover",
  read_only=True)`。接管仍是 `commit_local_write_authority_adoption`。残留围栏仍报
  `RESIDUAL_FENCE_STATE`。`(DaemonID, project)` 锁仍覆盖每个候选状态根。签发仍复检
  冷冻结各层，并用 `ed25519_stdlib.py` 签署含 `expires_at_utc` 的规范 10 字段载荷。
  冲突回执仍报 `GRANT_CONFLICT`。`migrate authorize-cutover` 保持
  `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`migrate import --intent=drill` 保持
  `MIGRATE_DRILL_NOT_YET_ENABLED`，`migrate unfreeze --revoke-receipt` 保持
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`。

## migrate unfreeze --revoke-receipt 推进与冷围栏复原（DL-52）

- `migrate unfreeze --revoke-receipt` 按
  `SHA256("revoke:" || target_id || challenge || revoke_secret)` 派生摘要，并要求
  该摘要同时等于 `active_grant.revoke_commit` 与回执中的 `revoke_commit`。不匹配时报
  `REVOKE_RECEIPT_MISMATCH`。已知答案输入 `target-001` / `challenge-abc` /
  `s3cret-revoke` 哈希的字节是 `revoke:target-001challenge-abcs3cret-revoke`。
- `(DaemonID, project)` 双锁从第一次读取一直持有到持久提交，并覆盖清单权威根。
  待同步的目录标记先用 `sync_manifest_durable` 收敛，再复核回执。校验通过后，清单经
  `sync_manifest_durable` 从 `migrated-out` 推进到 `revoke_unfreezing`，持久化
  `consumed_revoke_commit`，源端 `generation` 只递增一次。目标端保持 `REVOKED`。
  同一提交的重入不再递增。
- 若 `os.replace` 成功而父目录 `fsync` 失败，schema-v1 清单报
  `MANIFEST_DIR_SYNC_PENDING` 并留下待同步标记。重启时持有同一组双锁，先用
  `sync_manifest_durable` 收敛，再决定是否递增。先前 `migrated-out` 写入留下的标记
  会被收敛，撤销推进仍会执行；在 `revoke_unfreezing` 与 `consumed_revoke_commit`
  落盘之前，调用方不会报告该状态。
- 存储复原读取 `pre_freeze_state.json`，不读取部署清单。冻结记录缺失时报
  `FREEZE_STATE_MISSING`，并且发生在 generation 递增之前。共享
  `unfreeze_lvm_group_rw` 恢复卷可写，并证明 `lv_uuid`、`lv_attr` 含 `-w`、
  `blockdev --getro == 0`。宿主 `fstab` 在持有 `/var/run/mega2-fstab.lock`
  （`0600`，`flock(LOCK_EX)`）期间复原，父目录在释放锁之前无条件 `fsync`。
- 五态 `dropin_unfreeze_phase` 行走
  （`frozen -> unlinking -> unlinked -> dir_synced -> reloaded`）由 `DL-147`
  在同一个协调器内、revoke 推进之后完成。
- `migrate unfreeze --revoke-receipt` 在 `DL-94` 之前继续返回
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`。

## revoke 推进后的冷 drop-in 卸除（DL-147）

- `revoke_cold_fencing_restore` 现在在恢复 LVM 与 `fstab` 的同时完成冷
  drop-in 卸除，全程持有项目双锁，并且只有在
  `_require_revoke_unfreezing` 证明盘上已是带有匹配
  `consumed_revoke_commit` 的 `revoke_unfreezing` 清单之后才执行。
  `pre_freeze_state.json` 缺失或不匹配会在任何存储副作用之前拒行。
- `cleanup_dropin_after_revoke` 获取 `/var/run/mega2-fstab.lock` 后才重读
  持久化的 `dropin_unfreeze_phase`，随后推进
  `frozen -> unlinking -> unlinked -> dir_synced -> reloaded`。每次跃迁都
  先落盘再执行动作。unlink 前核对 `99-mega2-freeze.conf` 的 SHA-256；
  非本项目写出的文件不要求存在；自建空 `.d` 目录被删除；每个父目录都
  执行 `fsync`。
- `dir_synced` 执行 `systemctl daemon-reload`，并只进行一次权威
  `systemctl show -p DropInPaths <unit>` 探测。仍列出冻结文件时报
  `UNIT_DROPIN_CONFLICT`；探测失败时报 `STORAGE_FENCE_UNPROVABLE`，且
  持久阶段保持 `dir_synced`，绝不进入 `reloaded`。目录同步失败后的重试
  会收敛并卸除 drop-in，不会再次递增 generation。
- revoke 提交编码保持不变：
  `SHA256("revoke:" || target_id || challenge || revoke_secret)`，字段间
  无分隔符。公共 CLI 仍返回 `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`。

## 撤销解冻存储复原与逆序 PG 归还（DL-111）

- 冷启动只读 drop-in 卸除后，逐挂载组执行 `remount,rw`，并实测该组内核
  `ST_RDONLY`。重挂失败或仍为只读即报 `STORAGE_FENCE_UNPROVABLE`。
  `mount_groups` 证据缺失或为空即拒行，且每条记录的 `src` 与 `frozen` 路径
  都必须落在某个已记录的挂载组之内。
- `seal_frozen_groups` 在第一次 `chmod a-w` 之前采集每棵冻结树的 POSIX 权限，
  `export_identity_and_seal` 在第一次 `chmod` 之前把该映射以 `sealed_modes`
  写入 `pre_freeze_state.json`。该路径上冻结文档与 authority root 均为必填；
  盘上已有映射时重跑会复用它，而不会重新采集已封存的树。符号链接从不采集、
  封存或恢复，因此链接自身的权限绝不会被写到其目标上。
- 复原要求记录映射覆盖每个改名组的根条目以及被采集树的全部条目；缺失、为空
  或多余的条目在任何副作用之前即报 `FREEZE_STATE_MODES`。先恢复并回读记录的
  权限，再按逆序把冻结路径 rename 回原路径。冻结时记录的 `.mega2-owner-*`
  清单在每次 rename 前后核对（否则报 `UNFREEZE_OWNER_MARKER_MISSING`）。目标
  路径冲突在第一次 rename 之前拒行。
- 外置 PostgreSQL 归还读取已持久化的 `roles`，要求 `apply_order` 覆盖每一个
  已记录数据库，并且只通过限定的 `pg_terminate_backend`（`datname =
  ANY($managed_dbs)` 且 `usename = ANY($managed_roles)`）踢除受管会话。
  terminate 返回假时，在任何 ACL 语句之前停止归还。由于单参数
  `pg_terminate_backend` 只表示信号已发出，残留会话查询会在有界期限内轮询，
  始终不消失的会话报 `EXTERNAL_PG_DRAIN_INCOMPLETE`。
- 前像按逆 `apply_order` 从记录的直接 `datacl` 归还。grant option 按权限字母
  逐项读取：`C*c` 归还不带 grant option 的 CONNECT，只有 `c*` 才归还 grant
  option；`None`、`{...}` 文本数组与 `aclitem` 字符串列表按同一方式解析。
  仅通过 `PUBLIC` 继承的访问不会被重放成角色的直接授权。归还后逐库回读
  `datacl`，并与前像做语义比较，包含默认 ACL 以及 PostgreSQL 在首次
  `GRANT`/`REVOKE` 时物化的 owner 条目。缺少数据库前像即拒行。单条语句失败、
  单次回读失败或单次 `B` 探测失败都不会掩盖其后的数据库：每个数据库仍会被
  校验，随后以 `EXTERNAL_PG_RESTORE_INCOMPLETE` 汇总失败。
- 无关库 `B` 及其独立连接为必填；`B` 必须与每个受管数据库以及维护库不同，
  且在第一次副作用之前以 `pg_control_system()` 证明两个会话位于同一实例。
  随后在踢除之前、踢除轮询之间、踢除之后、各库归还之间以及全部完成之后，
  以全新且唯一的临时表写入 token 探测 `B`。token 未回读、token 被复用或采样
  次数不足，即报 `EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED`。
- 以经校验的渲染部署 compose 加上固定 `rollback-compose-<tx_id>.yml` 重建、
  `.Image` 相等、冻结时运行时证明、`ROLLBACK_IMAGE_MISSING`、不改共享
  `:latest`，以及 `mega2-active/...:current` 与 `pinned-images-override.yml`
  刷新，属于 DL-148 交接。本卡不重建容器。
- `migrate unfreeze --revoke-receipt` 维持
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`，直至 DL-94。

## 固定回滚 compose 重建与 `.Image` 证明（DL-148）

- 撤销重建必须提供渲染部署 compose，缺失即报
  `ROLLBACK_RENDERED_COMPOSE_MISSING`。渲染文件只读一次，其 SHA-256 必须等于
  每个已记录的 `rendered_compose_sha256`，每个传入的 overlay 也只读一次。
  以下所有拒行都发生在创建第一个容器之前。
- `rollback-compose-<tx_id>.yml` 只读一次，符号链接与非普通文件一律拒行。
  其服务集合必须等于已记录的 `existed` 服务，每个 image 必须是派生的
  `mega2-rollback-migrate:<tx_id>-<service>` tag，每个 `pull_policy` 必须仍为
  `never`。缺少服务、文件为空、image 未限定或 pull policy 被改动都予以拒行。
- 已校验的回滚字节会以 `0600` 私有暂存文件的形式发布在同一目录，并且每次
  Compose 调用之前都会重新核对暂存文件的摘要，因此 `up` 与 `ps` 消费的始终
  是被校验过的那份字节。
- 每条 `up` 与 `ps` argv 都先传渲染 compose，再传各 overlay，最后传暂存回滚
  文件，并带 `-p <project>` 与 `up --no-start --no-deps <service>`。首次重建
  之前会检查每个已记录的 `image_id`；本地镜像缺失即报
  `ROLLBACK_IMAGE_MISSING` 且不启动任何容器。`up --no-start` 之后，重建为该
  项目、该文件集合与该服务解析出恰好一个容器 id，要求该容器的 `.Image` 等于
  已记录的 `image_id`（否则报 `ROLLBACK_IMAGE_DRIFT`），并要求容器的环境变量、
  command、entrypoint、挂载与 network mode 等于冻结时容器（否则报
  `ROLLBACK_RUNTIME_DRIFT`）。inspect 与 start 从不使用裸服务名。
- 已记录的 `(restart_policy, max_retry_count)` 组合在任何副作用之前逐服务
  校验，存在上限时以 `--restart=<policy>:<count>` 复原，并从容器回读。
  策略缺失、计数为负或非整数，或在 `on-failure` 以外的策略上带上限，均予以
  拒行。
- 两种 pin 形式在启动任何容器之前完整发布，并在 authority root 内以排他锁
  串行化。`:current` tag 失败或 `pinned-images-override.yml` 写入失败时，会
  恢复此前的 tag 与此前的 `0600` override，并且不启动任何容器。每条 docker
  argv 在执行前都会检查：命令中出现 `:latest`，或 `docker tag` 目标没有 tag，
  即报 `SHARED_LATEST_MUTATION`。只启动字面量 `was_running is True` 的服务；
  非布尔标志在任何副作用之前拒行。
- `migrate unfreeze --revoke-receipt` 维持
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`，直至 DL-94。

## 纯 Python Ed25519、600k PBKDF2 与 Encrypt-then-MAC 分帧（DL-110）

- `scripts/deploy_local/py/ed25519_stdlib.py` 为无依赖 RFC 8032 实现，通过
  §7.1 测试向量，用于在缺少 `ed25519` 子命令的 `openssl` 宿主上签发切主授权
  回执。验签拒绝非规范点、`S >= L`，以及小阶公钥或 `R`。
- 密钥管理器在 `0700` 权威根内以 `0600` 落盘 Ed25519 私钥
  （`cutover-grant-signing.key`）并输出匹配的 `source_grant_key_sha256` 指纹。
- 主密钥派生固定为对 16 字节 `master_salt` 的 `600,000` 次
  `PBKDF2-HMAC-SHA256`，拆生 32 字节 `K_enc` 与 32 字节 `K_mac`；其它迭代
  次数一律拒绝。
- `openssl enc -aes-256-cbc -pbkdf2 -iter 1 -md sha256 -pass fd:<r_fd> -S
  <enc_salt_hex>` 仅经 `os.pipe()` 且置于 `pass_fds` 的 FD 接收
  `K_enc.hex().encode("ascii")` 这 64 个小写十六进制 ASCII 字节加一个结尾
  换行：口令与派生密钥绝不进入 `argv`，`K_mac` 绝不写入该管道。固定 `K_enc`
  向量（`0a00ff` 后接 29 个 `01`）双向互解成功；仅将第 2 字节改为 `02` 即
  得到不同密文。
- 规范头 JSON（`sort_keys=True`、紧凑分隔符、`ensure_ascii=False`，排除
  `final_snapshot_sha256` 与 `mac_hex`）按长度定界：
  `final_snapshot_sha256 = SHA-256(u32be(len(hdr)) || hdr || master_salt ||
  enc_salt || raw_ciphertext)`。
- `payload_mac = HMAC-SHA256(K_mac, b"mega2-payload-v1\x00" ||
  plaintext_tar_stream)` 取代明文 `payload_sha256`；外层 `HMAC-SHA256` 覆盖
  定界头、盐值、`raw_ciphertext` 与快照摘要，错口令在解密前即被确定性拒收，
  单字节篡改亦被拒。截断的 `mac_hex` 在解密前以 `BUNDLE_MAC_MISMATCH` 拒行。
- 本卡中 `deploy-local.sh migrate export` 维持 `MIGRATE_EXPORT_NOT_YET_ENABLED`
  拒行。

## 演练导包物理身份、尾部 2PC 与跨代际守卫（DL-114）

- `migrate export --intent=drill` 在导出中采集 `pg-physical-identity.json`
  （每受管库含 `qualified_metadata_family` 绑定），并在尾部复核
  `pg_prepared_xacts == 0`（否则 `EXTERNAL_PG_PREPARED_XACTS_PRESENT`）。
- `--from-backup <archive>` 在任何工作前校验：损坏归档、符号链接或非普通文件
  报 `DRILL_BACKUP_INVALID`，异项目归档报 `DRILL_BACKUP_PROJECT_MISMATCH`，
  清单缺少 `qualified_metadata_family` 报
  `PG_IDENTITY_QUALIFIED_FAMILY_MISSING`。清单成员仅在其为严格小于 32 MiB
  的普通文件时读取。合法同项目归档产出 `bundle_kind="drill"` 导出。每个导出
  成员经 `O_CREAT|O_EXCL|O_NOFOLLOW` 临时文件写成 `0600`，再 `fsync` 并
  `fsync` 目录。
- `--quiesce-briefly` 中途失败时复核 Redis/RustFS/`ST_RDONLY` 哨兵零变化
  （否则 `DRILL_STORAGE_SENTINEL_CHANGED`），且导出目录无新增文件。
- 同项目跨代际撕裂快照（`PG=N vs RustFS=N-1`）报
  `DRILL_CROSS_GENERATION_MISMATCH`，导出目录逐字节不变。
- 本卡仅开放 `migrate export --intent=drill`：裸调用报
  `DRILL_CONSISTENT_SOURCE_REQUIRED`（不再报 `MIGRATE_EXPORT_NOT_YET_ENABLED`），
  而 `--intent=cutover` 维持 `MIGRATE_CUTOVER_NOT_YET_ENABLED` 至 `DL-154`。

## authorize-cutover Ed25519 授权回执与跨状态根锁死（DL-36）

- `authorize-cutover` 先调
  `inspect_local_write_authority(manifest, "migrate_authorize_cutover",
  read_only=True)`；`drill` 包被拒（`GRANT_BUNDLE_KIND`），残留围栏态报
  `RESIDUAL_FENCE_STATE`。
- 清单先经 `sync_manifest_durable` 提交 `active_grant` 与 `migrated-out`；
  仅当持久写入被证明后才以 `ed25519_stdlib.py` 签署 10 字段规范载荷
  `(source_deployment_id, source_generation, grant_tx_id, target_id,
  target_challenge, revoke_commit, freeze_seq, final_snapshot_sha256,
  issued_at_utc, expires_at_utc)` 并写出 `cutover-grant-receipt.json`。
- 同一 10 元组幂等；不同 `revoke_commit`（或任一身份字段）立即报
  `GRANT_CONFLICT` 且零签发。
- `migrate show-grant-pubkey` 在 `--dry-run` 或私钥已存在时纯只读；仅私钥
  缺失且非 `--dry-run` 时才在全部候选 `$XDG`/`$HOME`/`MEGA2_DEPLOY_DIR` 状态
  根的项目双锁内惰性创建。
- `active_grant` 提交后，一切普通写入口（`deploy`、`start`、`rebuild`、
  `backup`、`restore`、`update`）跨全部状态目录与冷重启均报
  `AUTHORITY_STATE_BLOCKED`。
- `migrate authorize-cutover` 维持 `MIGRATE_CUTOVER_NOT_YET_ENABLED` 至
  `DL-154`；`--revoke-receipt` 在本卡保持关闭，并由 DL-94 开放。

## show-grant-pubkey O_EXCL 惰性建钥与授权前证明（DL-146）

- `--dry-run` 的 `migrate show-grant-pubkey` 对密钥路径零写入：密钥文件、
  权威根与全部锁根均保持不变。
- 非 `--dry-run` 惰性初始化在全部候选状态根持项目双锁，以 `O_EXCL` 写
  `0600` 临时密钥文件并 `fsync`，再经 `os.link(tmp, key_path)` 发布，使既有
  密钥命中 `EEXIST` 而绝不覆写；临时文件恒被删除且父目录 `fsync`。新建密钥
  文件权限为 `0600`。
- 仅当六项授权前证明全部通过才签发切主回执：Stage 2、Stage 3、`D(unit)`
  drop-in 扫描、外置 `t0 -> t1`、`pg_controldata` 与树摘要；任一失败即报
  `GRANT_PRECONDITION_FAILED`（或缺项报 `GRANT_PRECONDITION_MISSING`）且零签发。
- 源端 `smaps` 探针拒收含 `mw` 之 `VmFlags`（`SOURCE_WRITABLE_MAPPING`）；
  Darwin `lsof -n -P -F ftpan` 捕获必须含 `ftxt` 映射
  （`DARWIN_LSOF_FTXT_MISSING`）。
- 外部 `fstab` 被 `vi` 替换或 `os.link` 命中 `EEXIST` 竞态时绝不覆写：两路
  均报 `FSTAB_ENTRY_CONFLICT` 并保持外部 fstab 逐字节不变。
- `migrate import --intent=drill` 维持 `MIGRATE_DRILL_NOT_YET_ENABLED`。
  `migrate unfreeze --revoke-receipt` 在本卡保持关闭，并由 DL-94 开放。

## migrate unfreeze --revoke-receipt 推进与冷只读复原（DL-52）

- `migrate unfreeze --revoke-receipt` 推导
  `SHA256("revoke:" || target_id || ":" || target_challenge || ":" ||
  revoke_secret)`，要求其等于 `active_grant.revoke_commit` 与回执自身
  `revoke_commit`；不匹配即报 `REVOKE_RECEIPT_MISMATCH`。
- 校验通过后清单经 `sync_manifest_durable` 由 `migrated-out` 推进至
  `revoke_unfreezing`，持久化 `consumed_revoke_commit` 并仅使源端
  `generation` 单次递增。
- 若 `os.replace` 后父目录 `fsync` 失败，重启时在项目双锁内先以
  `sync_manifest_durable` 收敛清单，绝不二次增代。
- 共享 `unfreeze_lvm_group_rw` 恢复卷可写并核验全 3 项读数一致
  （`lv_uuid`、`lv_attr` 为 `-w`、`blockdev --getro == 0`）；宿主 `fstab` 在
  宿主锁（`/var/run/mega2-fstab.lock`，`0600`）内复原，随后无条件目录
  `fsync`。
- `migrate unfreeze --revoke-receipt` 在本卡保持关闭，并由 DL-94 开放。

## 宿主锁内五态 drop-in 卸除（DL-147）

- `revoke_cold_fencing_restore` 先把清单从 `migrated-out` 推进到
  `revoke_unfreezing`，再卸除 `pre_freeze_state.json` 记录的冷启动只读
  drop-in。该推进必须已经持久，且存在 `consumed_revoke_commit`，否则拒绝卸除。
  源端 `generation` 只递增一次，目标端保持 `REVOKED`。
- 卸除在宿主锁内走过 `frozen -> unlinking -> unlinked -> dir_synced ->
  reloaded`。`unlinking` 在 unlink 之前持久化；`unlinked`、`dir_synced` 与
  `reloaded` 分别在 unlink、目录同步与 reload 之后持久化。返回的相位列表是
  实际写入的序列，包括从中间状态恢复的后缀。
- 仅当 `frozen_unit_sha256` 存在且仍然匹配时才删除现存 drop-in。摘要缺失或
  文件被改动即报 `UNIT_DROPIN_CONFLICT` 并保持原状。`systemctl show` 失败或
  输出为空时，相位停在 `dir_synced`。进入 `reloaded` 后若 drop-in 再次出现，
  予以拒绝且不删除。
- `migrate unfreeze --revoke-receipt` 在本卡保持关闭，并由 DL-94 开放。

## 固定 rollback-compose 重建与 `.Image` 核验（DL-148）

- 撤销重建以不跟随符号链接的方式读取 `rollback-compose-<tx_id>.yml`，并要求
  文件中的服务集合等于记录的 `existed` 服务。每个 image 必须是推导出的
  `mega2-rollback-migrate:<tx_id>-<service>` 标签。缺少服务、空文件或未限定
  镜像名，都在创建任何容器之前拒行。
- 第一次重建前先检查每一个记录的 `image_id`。本地镜像缺失即报
  `ROLLBACK_IMAGE_MISSING`，且不启动任何服务。`compose up --no-start` 之后，
  按该项目、文件和服务解析出唯一容器 id，并要求该容器 `.Image` 等于记录的
  `image_id`（否则报 `ROLLBACK_IMAGE_DRIFT`）。inspect 与 start 不使用裸服务名。
- 在这些容器 id 上恢复记录的 restart policy。仅字面量 `was_running is True`
  会被启动。非布尔标志在任何变更之前拒行。
- 每条 docker 参数在执行前检查。命令出现 `:latest`，或 `docker tag` 目标没有
  tag，即报 `SHARED_LATEST_MUTATION`。随后刷新项目标签
  `mega2-active/<project>/<service>:current` 与
  `pinned-images-override.yml`（`pull_policy: never`，`0600`）。
- `migrate unfreeze --revoke-receipt` 在本卡保持关闭，并由 DL-94 开放。

## 撤销解冻断点前滚与 CLI 解锁（DL-94）

- `revoke_unfreezing` 重入要求传入回执等于 `consumed_revoke_commit`。回执不同
  即报 `REVOKE_RECEIPT_MISMATCH` 或 `AUTHORITY_STATE_BLOCKED`，清单保持不变。
  源端 `generation` 不再二次递增。
- 恢复过程持有 `revoke-unfreeze.lock`，并在任何复原之前把调用方事务绑定到
  `revoke_unfreezing.tx_id`、`freeze_intent.tx_id` 与冻结文档。逆序 rename
  之后若冻结路径已消失、原路径仍保留冻结时的 owner marker，则视为已经复原。
- 外置 PostgreSQL 前像归还与固定镜像重建在删除任何围栏文件之前核验。成功
  重入后，外置 PG 前像未归还次数与固定镜像容器重建未完成次数之和为 0。
  `NULL` 的 `datacl` 视为默认 PUBLIC ACL，并忽略 ACL 顺序。
- 清理先写入 `revoke-cleanup-<tx_id>.json`，再删除回滚标签、
  `rollback-compose-<tx_id>.yml` 与 `pre_freeze_state.json`。标签已经不存在
  视为成功。清理过程中的崩溃从该日志续行。完成后 `pre_freeze_state.json`
  残留次数与 `rollback-compose` 残留次数之和为 0，源端权威清单恢复为洁净
  活跃可写主态，且不再二次递增 `generation`。
- `migrate unfreeze --revoke-receipt` 已开放。缺失回执报
  `REVOKE_RECEIPT_REQUIRED`。无法读取的回执报 `REVOKE_RECEIPT_INVALID`。
  开放后的入口接入宿主、Docker 与 PostgreSQL 驱动，不再应答
  `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED`。

#### `migrate import --intent=drill`：认证解包与重绑围栏（DL-34）

演练归档是 encrypt-then-MAC 封信封。`seal_bundle()` 以 PBKDF2-HMAC-SHA256 派生 `k_enc`/`k_mac`，并使用钉住的 OpenSSL AES-256-CBC 流加密载荷。`open_bundle()` 先重算分帧快照，再校验外层 `HMAC-SHA256`（`BUNDLE_MAC_MISMATCH`），随后解密并复验 `payload_mac`（`BUNDLE_PAYLOAD_MAC_MISMATCH`）。非 `drill` 归档以 `DRILL_ARCHIVE_REQUIRED` 拒收。生产者把被认证的载荷打包为确实携带 `pg-physical-identity.json` 的 tar，头部的 `physical_identity_member` 标记同样受该 MAC 保护；未认证的旁路文件不能作为身份凭据。

解包落在独占创建的 `0700` 工作区 `mega2-drill-workspace-<run_id>`，run id 必须文件名安全。预留只经一次独占 `mkdir` 完成：已存在的工作区报 `DRILL_WORKSPACE_COLLISION`，在 `mkdir` 竞争落败的一方绝不删除胜出方的目录。Tar 校验在首次写入之前拒绝绝对路径、`..` 回溯、链接、设备、不支持的类型、规范化后重复的目标（`payload/a` 与 `payload/./a`，以及在大小写不敏感文件系统上冲突的大小写拼写）与文件/目录祖先冲突；随后逐成员解压，因此在一次成功写入之后发生的失败同样会在错误离开前擦除本次工作区。HMAC 失配、不安全 tar 成员（`ARCHIVE_TAR_UNSAFE`）、解压错误以及其他任何失败都会擦除该工作区。

畸形信封（JSON 数组、缺失 header 对象、非十六进制 `raw_ciphertext`）只校验一次，并在认证之前以 `DRILL_ARCHIVE_REQUIRED` 拒收；`drill_import_command` 输出结构化错误并以 2 退出。`KeyboardInterrupt` 等非 `Exception` 信号先擦除工作区再原样抛出。只读权限检查在所有支持的状态根目录调用 `inspect_local_write_authority(manifest, "migrate_import_drill", read_only=True)`，包括 `$XDG_CONFIG_HOME/mega2/secrets`；任一根目录拒绝即整体拒收，完全没有状态根目录时以 `DRILL_AUTHORITY_ROOT_REQUIRED` 拒收。操作矩阵是唯一的状态判定，冻结主态返回 `AUTHORITY_STATE_BLOCKED`。

含 `pg-physical-identity.json` 的归档需要 `DEP-DL-07` 支持，否则在任何字节写入之前以 `MEGA2_IDENTITY_REBIND_UNSUPPORTED` 拒收：该门读取已认证的头部标记与已认证的 tar 成员名，而不是解压结果。`--target-server-address` 重绑检查需要已接线的 docker 驱动（`DRILL_REBIND_DRIVER_REQUIRED`）、不可变镜像引用（`DRILL_IMAGE_PIN_REQUIRED`；`@sha256:<64 位十六进制>` 或 64 位十六进制镜像 ID，因此可变的 `mega2:verify-clone` 默认值被拒）、`--pull never`（`DRILL_PULL_POLICY_REQUIRED`）以及已认证的归档身份（`DRILL_REBIND_IDENTITY_REQUIRED`）。随后执行 `docker run --rm --pull never --network none --entrypoint mega2 <固定镜像> service rebind-storage-identity --target-server-address ... --expected-identity-json ...`。只有 `DEP-DL-07` 的拒收码 `22` 与 `23` 报告 `DRILL_TARGET_REBIND_REFUSED`；`rc 0` 报告 `DRILL_TARGET_REBIND_UNEXPECTED`（真实正例属 `DEFER-DL-04`），其他任何结果报告 `DRILL_REBIND_VERIFICATION_UNAVAILABLE`。所有结果都会擦除工作区。`verify-clone` 必须显式仅连接 internal 网络，不得发布端口，不得有 `network_mode`，并带 `MEGA2_OUTBOX_DISABLED=1` 与 `MEGA2_VERIFY_CLONE=1`；`MEGA2_OUTBOX_DISABLED` 只是标记，因为 `mega2` 无条件启动 outbox worker，真正的隔离来自仅 internal 的网络。公开 CLI 保持 `MIGRATE_DRILL_NOT_YET_ENABLED`，缺少路径的 `migrate import --intent=drill` 先由关闭的门控应答；缺失路径的 `DRILL_ARCHIVE_REQUIRED` 只有在 `DL-95` 开放该入口后才可达。

## revoke_unfreezing 崩溃前滚与开放 --revoke-receipt CLI（DL-94）

- 当清单已处 `revoke_unfreezing` 时重入 `migrate unfreeze --revoke-receipt
  {file}` 会调用 `inspect_local_write_authority(manifest,
  "migrate_unfreeze_revoke", read_only=True)` 并核验 `consumed_revoke_commit ==
  supplied_revoke_commit`；异回执即 Fail-Closed 拒行
  （`AUTHORITY_STATE_BLOCKED` / `REVOKE_RECEIPT_MISMATCH`），清单逐字节不变。
- 前滚绝不二次递增源端 `generation`，归还全部外置 PG 前像并完成固定
  `.Image` 重建使两类残留计数均为 0；随后清除 `pre_freeze_state.json` 与
  `rollback-compose-<tx_id>.yml`（两类残留计数均为 0），并将清单恢复为洁净
  活跃可写主态（`active_grant`、`freeze_intent`、`revoke_unfreezing` 与
  `challenge_state` 围栏全部清零）。
- 缺失或不可读回执报 `REVOKE_RECEIPT_REQUIRED`。
- 本卡正式开放 `deploy-local.sh migrate unfreeze --revoke-receipt {file}`；
  `authorize-cutover` 与 `export --intent=cutover` 维持
  `MIGRATE_CUTOVER_NOT_YET_ENABLED`，`import --intent=drill` 维持
  `MIGRATE_DRILL_NOT_YET_ENABLED`。

#### 演练恢复溯源、可写载荷、静默 outbox 与维持禁闭的切主 CLI（DL-149）

演练归档仍是 DL-34 的 encrypt-then-MAC 封信封：PBKDF2-HMAC-SHA256 主密钥、钉住的 OpenSSL AES-256-CBC 流、`payload_mac` 与外层 HMAC。只消费 `DL-114` `bundle_kind="drill"` 归档；缺失路径、不可读文件或异种类型仍报 `DRILL_ARCHIVE_REQUIRED`。受 HMAC 保护的 `physical_identity_member` 标记以及任何 `pg-physical-identity.json` 成员都需要 `DEP-DL-07`。支持标志关闭时以 `MEGA2_IDENTITY_REBIND_UNSUPPORTED` 拒收。固定镜像仍通过 `rebind-storage-identity` 实际请求；归档旁未认证的旁路文件不能作为身份凭据。

现役清单与 DL-34 一样从同一组权威根解析，包括 `$XDG_CONFIG_HOME/mega2/secrets`。权限与 `generation` 都在任何工作区或恢复写入之前从该快照读取。现役代际与归档不符，或驱动期望与现役代际冲突，均报 `ARCHIVE_GENERATION_MISMATCH` 且写入字节数为 0。没有现役清单时必须由驱动提供代际，否则报 `ARCHIVE_GENERATION_REQUIRED`。认证与代际比较发生在创建 `mega2-drill-workspace-<run_id>` 之前。

`restore_drill_workspace()` 独占创建全新目标。已存在的目录以 `DRILL_RESTORE_DESTINATION_EXISTS` 拒收且绝不删除，包括本次在创建竞争中失败的情形。辅助函数只清理自己创建的树；后续失败也只擦除该自有树。每个 `.mega2-authority.json` 成员只落到 `provenance/source-authority-anchor.json`，每个 `pg-physical-identity.json` 成员只落到 `provenance/`。还原后的 `/var/lib/mega2` 保留归档 POSIX 模式并只增加属主写位，目录模式在复制子项之后按归档元数据恢复。缺少载荷根时报 `DRILL_PAYLOAD_REQUIRED`。

孤立 `verify-clone` 只把该还原后的 `payload_root` 挂到 `/var/lib/mega2`，因此 provenance 留在克隆之外。`start_verify_clone_outbox_worker()` 启动与同一 `pg` 驱动和载荷绑定的真实 `outbox_worker`。证明要求非空的 `cl_webhook_outbox` 哨兵、一次已观察到的周期以及不变的快照；任何退出路径都会停止工作线程，包括启动证据无效的情形。恢复写入之前就必须提供 `pg`。

`migrate import --intent=drill` 仍答 `MIGRATE_DRILL_NOT_YET_ENABLED`。`migrate import --intent=cutover`、`migrate authorize-cutover` 与 `migrate cutover` 答 `MIGRATE_CUTOVER_NOT_YET_ENABLED`。`migrate prepare-target` 答 `MIGRATE_TARGET_NOT_YET_ENABLED`，`migrate revoke-cutover` 答 `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED`。`migrate unfreeze --revoke-receipt` 保持开放。

#### `migrate import --intent=drill`：认证解包、`DRILL_ARCHIVE_REQUIRED`、`DEP-DL-07` 与孤立 `verify-clone`（DL-34）

**认证解包与长度分帧。** 演练归档是 encrypt-then-MAC 封信封：`seal_bundle()` 以 PBKDF2-HMAC-SHA256 派生 `k_enc`/`k_mac`，以 HMAC-SHA256 计数器模式密钥流加密 tar 载荷，在头部记录 `payload_mac = HMAC-SHA256(K_mac, b"mega2-payload-v1\x00" || plaintext)`，并以 `u32be(len)` 长度分帧的 `final_snapshot_sha256` 与外层 `HMAC-SHA256`（`mac_hex`）绑定规范头部、两枚盐与密文。`open_bundle()` 先重算快照，再校验外层 MAC（`BUNDLE_MAC_MISMATCH`），随后解密并复验 `payload_mac`（`BUNDLE_PAYLOAD_MAC_MISMATCH`）。解包落在 `0700` 工作区 `mega2-drill-workspace-<run_id>`；任何拒收——HMAC 失配、`payload_mac` 失配、不安全 tar 成员（`ARCHIVE_TAR_UNSAFE`：绝对路径、`..` 回溯、链接或设备节点）或异种 `bundle_kind`——都会在错误离开函数前立即擦除该工作区，被拒归档不留任何明文。

**只消费 `DL-114` `bundle_kind="drill"` 归档。** `open_drill_archive()` 对缺失或不可读归档、异种 `bundle_kind` 以及无路径的 `--intent=drill` 导入报 `DRILL_ARCHIVE_REQUIRED`；无路径的 `--intent=cutover` 导入维持关闭门控 `MIGRATE_CUTOVER_NOT_YET_ENABLED`。`source_generation` 与期望代际不符的跨代归档报 `ARCHIVE_GENERATION_MISMATCH`（由 `DL-149` 交付）。工作区擦除未能完成时报 `DRILL_WORKSPACE_WIPE_FAILED`。

**已冻结主态阻断演练。** `run_drill_import()` 解析现役 `deployment-manifest.json`，`migrate_import_drill_authority()` 调 `inspect_local_write_authority(manifest, "migrate_import_drill", read_only=True)`，且额外要求 `challenge_state` 为 `clean`（任何 `cutover-frozen`、`migrated-out`、`PENDING`、`committing`、`COMMITTED`、`REVOKED` 均报 `AUTHORITY_STATE_BLOCKED`）。在 `DL-75` 接管 `manifest.py` 之前，`register_manifest_ops()` 确认 `migrate_import_drill` 已登记在 `OP_MATRIX`。

**`DEP-DL-07` 先于一切启动。** 含 `pg-physical-identity.json` 的演练归档在重绑支持标志关闭时报 `MEGA2_IDENTITY_REBIND_UNSUPPORTED` 并擦除已解包工作区；物理标识绑定的归档即使配合 `--pull never` 的固定镜像，也拒绝对 `--target-server-address` 重绑（`DRILL_TARGET_REBIND_REFUSED`；非 `never` 的拉取策略更早以 `DRILL_PULL_POLICY_REQUIRED` 拒行）。真实正例重绑路径保留在 `DEFER-DL-04` 之下。

**孤立 `verify-clone`。** `verify_clone_compose()` 把 `<project>-verify-clone` 服务接入仅内部的 `verify-clone-internal` 网络（`internal: true`，不发布端口），并设 `MEGA2_OUTBOX_DISABLED=1`；`verify_clone_is_isolated()` 对发布端口或接入未知网络的 compose 拒行。DL-34 的公开 `migrate import --intent=drill` 入口维持关闭（`MIGRATE_DRILL_NOT_YET_ENABLED`）。DL-95 正式开放该入口及 `migrate drill-cleanup`；`migrate export`、`migrate unfreeze` 与 `migrate unfreeze --revoke-receipt` 维持既有门控码。

#### 演练账本、并发清理与开放的演练 CLI（DL-95）

`--print-config` 发布 `paths.drill_runs_dir`（默认 `<project_dir>/drill-runs`）。任何资产创建之前，`start_drill_run()` 以 `0600` 原子写入 `drill-runs/<run_id>.json`，状态为 `planned`，并对父目录执行 `fsync`。计划记录已经包含工作区、恢复根，以及临时分配的工作根。发生中断时不会再有未登记的明文；清理只使用这些路径。

`migrate drill-cleanup` 默认读取当前 boot id，跳过仍持有 `flock` 的活跃会话，并在读取和删除每行期间保持独占锁。失效行可幂等删除。越出所记录运行根的资产只报所有权错误而不会被删除，单个损坏账本不会阻断其他行。不支持的位置参数和 `--dry-run` 会被拒绝，而不会误删数据。

`--drill-policy destroy` 删除资产与账本，`retain` 保留供清理。`migrate import --intent=drill` 接受 `--passphrase-file` 或 `--passphrase-fd`；缺失路径仍返回 `DRILL_ARCHIVE_REQUIRED`，不含 `MIGRATE_DRILL_NOT_YET_ENABLED`。本卡正式开放演练导入与演练清理入口。

#### 跨平台 Compose 拓扑、同索引架构重映射、内网演练与目标 CA 续接（DL-53）

**重写针对真实发布的 Compose 文件逐服务进行。** `rewrite_compose_topology()` 作用于真实的 `linux-megaui-compose.yml`、`linux-storage-only-compose.yml`、`macos-orbstack-megaui-compose.yml` 与 `macos-orbstack-storage-only-compose.yml`。`network_mode`、发布端口与监听绑定一同切换：`mega2`、`megaui-next`、`megaui-collab` 在 Linux Docker 上使用主机网络（`command --host 127.0.0.1 -p <port>`、`HOSTNAME=127.0.0.1`、`MEGA_COLLAB_BIND=127.0.0.1`、无 `ports:`），在 macOS OrbStack 上使用 Compose 桥接网络（`--host 0.0.0.0`、`HOSTNAME=0.0.0.0`、`MEGA_COLLAB_BIND=0.0.0.0`、`ports: 127.0.0.1:<port>:<port>`）。容器内 healthcheck 跟随该服务的监听端口。

**RustFS 内部 endpoint 跟随消费方的网络模式。** 位于 Compose 桥接网络的消费方保留 `http://rustfs:9000`；运行在主机网络的消费方改用已发布的 `http://127.0.0.1:29000`，因为主机网络容器没有 Compose 服务 DNS。公共 endpoint 在 Linux Docker 上是 `http://127.0.0.1:29000`，在 OrbStack 上是 `http://{project}-rustfs.orb.local:9000`；源文件缺少 `MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL` 时 OrbStack 目标会补上该键，UI 桶路径（如 `/mega2`）保持不变。所有服务间引用（`MEGA_DATABASE__DB_URL`、`MEGA_REDIS__URL`、`DATABASE_URL`、`DATABASE_ADMIN_URL`、`MEGA_OAUTH__WEBSITE_API_BASE_URL`、`MEGA2_PUBLIC_BASE_URL`、`MEGA_COLLAB_INTERNAL_URL`）都被改写为该消费方真正可达的地址：主机网络消费方用 `127.0.0.1:<主机端口>`，桥接消费方用 `<service>:<容器端口>`。因此迁往 Linux 时会为主机网络消费方发布 `postgres`（`127.0.0.1:15433:5432`）与 `redis`（`127.0.0.1:16380:6379`）；若主机网络消费方无法到达某个对端，则直接以 `NETWORK_MODE_UNSUPPORTED` 拒绝，而不会留下坏引用。

**RustFS 的发布方式与拓扑记录跟随目标平台。** 目标为 OrbStack 时 `rustfs` 服务增加 `container_name: <project>-rustfs` 并移除 `ports:`；目标为 Linux Docker 时移除 `container_name` 并发布 `127.0.0.1:29000:9000`。`x-rustfs-topology` 记录目标平台、项目、内部、主机与公共 endpoint。记录的平台与 `source_platform` 不一致时以 `PLATFORM_MISMATCH` 拒绝；compose 中不含已发布的 RustFS endpoint 字段时以 `RUSTFS_INTERNAL_ENDPOINT` 拒绝。`internal_endpoint_preserved(before, after)` 根据 `after` 中每个服务**自身**的 `network_mode` 重新计算必需值（绝不使用重写刚写入的常量），拒绝声称 `http://rustfs:9000` 的主机网络服务，也拒绝丢弃 `before` 中原有内部 endpoint 的重写。

**演练导出记录导入所需的证据。** `migrate export --intent=drill` 把 `source_platform`、`target_arch` 与 `project` 写入密封头部，并在调用方提供时复制 OCI 索引（`index_document`、`index_digest`、`recorded_index_digest`）、`compose` 与 `image`。只有已记录不可变索引的原始字节会被解析：`resolve_index_platform()` 用记录的摘要校验 `sha256(raw_index_bytes)`（`MANIFEST_INDEX_MISMATCH`），选择 platform 声明为 Linux 且架构匹配的子镜像（`x86_64`/`aarch64` 会被归一化），缺失子镜像时在恢复或克隆之前以 `MANIFEST_PLATFORM_MISSING` 拒绝。归档中记录的 `target_arch` 绝不覆盖本机架构：它以 `archive_target_arch` 保存，因此两者不一致即视为跨平台迁移。跨平台迁移缺少索引文档时以 `MANIFEST_INDEX_MISMATCH` 拒绝；记录了索引摘要但未随包提供索引文档的归档同样拒绝，除非操作者给出显式映射。`migrate import --intent=drill ... --map-image [registry[:port]/]<repo>@sha256:<64 hex>`（空格与 `=` 两种写法）即该显式回退：逐段校验、始终生效并如实上报（`platform.source == "map-image"` 并附上索引提供的 `index_child_digest`）；标签、空的仓库分段、非法 registry 或尾随换行都以 `MAP_IMAGE_INVALID` 拒绝。演练导入与演练清理入口保持 DL-95 的开放状态；DL-149 的恢复、代际、outbox 与所有权约束继续有效，本卡不新增任何切主入口。

**内网演练可从真实 CLI 完成。** 当归档头部为 `intranet: true` 时，`migrate import --intent=drill` 路由到 `run_intranet_drill()`：同一份已准备、已重写的配置同时驱动隔离探针、返回的 `intranet.compose`，以及启动真实 `outbox_worker` 的克隆。`intranet_probe()` 在克隆自身的 `internal: true` 网络上运行已准备的镜像，要求子网内 RustFS 可达且公网不可达；观测值必须严格为 `public is False` 与 `internal is True`，否则以 `DRILL_NETWORK_NOT_ISOLATED` 拒绝；既无探针也无运行时则以 `DRILL_NETWORK_PROBE_REQUIRED` 拒绝。克隆携带 `MEGA2_OFFLINE=1`、重写后的 endpoint 与恢复出的 `/var/lib/mega2`，要求非空的 `cl_webhook_outbox` 哨兵与至少一个 worker 周期，并在所有路径上停止 worker。

**目标 `external` 私有 CA 续接与可恢复的 397 天 leaf。** `verify_target_external_ca()` 要求 `0700` 的 CA 目录，其 `0600` 的 `ca/key.pem` 必须与 `ca/ca.crt` 配对（`TLS_CA_KEY_MISMATCH`）、证书为有效的 `CA:TRUE`、目录内无第二把私钥（`TLS_CA_KEY_CONFLICT`）、CA 剩余有效期不少于 398 天（以结构化 `TLS_CA_EXPIRY_WARNING` 报告并以 `TLS_CA_RENEWAL_BLOCKED` 拒绝）；配对校验先于任何 leaf 字节写入。随后 `dl_target_leaf_cert issue-target-leaf --ca-dir <ca> --out-dir <leaf> --bind <ip> [--dns <hostname>] [--days <n>]` 签发上限为 397 天的 leaf（`TARGET_LEAF_DAYS`）；`--days` 超过上限或不是正数均以 `TLS_ARGUMENT_INVALID` 拒绝。DNS 输入只能是单个主机名，不能是 SAN 列表。该操作对输出版本加锁，拒绝 CA 与输出的别名以及非自有文件，校验暂存对，并通过带日志的代换发布：上一代 `server.crt`/`key.pem` 在父目录 `fsync` 提交前始终在线，`fsync` 失败会恢复上一代，两次 rename 之间崩溃则由下一次运行的 `_reconcile_target_leaf_swap()` 收尾。CA 续期阈值与公共信任根切换仍归 `DL-150`；`migrate prepare-target` 仍归 `DL-112`，`migrate revoke-cutover` 与 `migrate cutover` 仍归 `DL-154`。

#### `drill-runs` 账本、`flock` 保活 `drill-cleanup`、`--drill-policy` 与开放的演练 CLI（DL-95）

**创建任何资产之前先落 `0600` 账本。** `drill_runs_dir(config)` 解析 `--print-config` 的 `paths.drill_runs_dir`；该键缺失时回落到 `<paths.project_dir>/drill-runs`；空路径以 `DRILL_RUNS_DIR_REQUIRED` 拒行。`start_drill_run()` 先取得独占 `flock`，避免并发会话覆盖账本，再由 `plan_drill_run()` 通过暂存 `0600` 临时文件、文件 `fsync`、`os.replace` 与父目录 `fsync` 写出 `drill-runs/<run_id>.json`。记录在任何演练资产之前登记 `status: "planned"`、`owner_pid`、`boot_id`、`policy` 与空 `assets` 列表，随后翻为 `active`。同一账本的第二个会话以 `DRILL_RUN_LOCKED` 拒行。不安全的 `run_id` 在任何写入前以 `DRILL_RUN_ID_INVALID` 拒行。缺失归档在创建账本之前应答 `DRILL_ARCHIVE_REQUIRED`。

**并发安全的 `drill-cleanup`。** `migrate drill-cleanup`（可带 `--run-id`）扫描账本：另一活跃会话仍持有 `flock` 时，该行记入 `kept_active`，账本与资产都不触碰；否则 `drill_run_alive()` 复核内核 PID 与 `boot_id`，失效行连同其全部已记资产与锁文件一并清除。资产删除遇到 `PermissionError` 时报 `DRILL_ASSET_REMOVE_FAILED`。再次运行报告 `scanned: 0` 与 `cleaned: []`，清理幂等。

**`--drill-policy destroy|retain`。** `run_drill_import_with_ledger()` 先登记账本、执行演练、把工作区与恢复根记为资产，再经 `finish_drill_run()` 收尾：`destroy` 擦除资产、账本与锁文件；`retain` 保留账本（`status: "done"`、`retained: true`）待后续 `drill-cleanup` 处理。其他策略以 `DRILL_POLICY_INVALID` 拒行。演练失败时销毁账本资产，不留下明文。

**演练 CLI 开放。** `MIGRATE_DRILL_CLI_OPEN` 与 `MIGRATE_DRILL_CLEANUP_CLI_OPEN` 翻为真，`migrate import --intent=drill` 与 `migrate drill-cleanup` 改为分派而非拒行：缺失归档路径现在应答 `DRILL_ARCHIVE_REQUIRED`（绝非 `MIGRATE_DRILL_NOT_YET_ENABLED`），`drill-cleanup` 则针对 `drivers["runs_root"]` 或 `print-config` 路径执行。

#### 跨平台拓扑、同 index 架构重映射、内网演练与目标端 CA 延续（DL-53）

**双向重写实际交付的拓扑字段。** `rewrite_compose_topology()` 更新 `MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL`、`MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL`、`S3_ENDPOINT` 与 `S3_PUBLIC_URL`。Linux Docker 的内部与公开端点均为 `http://127.0.0.1:29000`；macOS OrbStack 的内部端点为 `http://rustfs:9000`，公开端点为 `http://{project}-rustfs.orb.local:9000`。MegaUI 的 `/mega2` 等 bucket 路径完整保留。RustFS 服务按目标增删 `{project}-rustfs` 容器名与 `127.0.0.1:29000:9000` 发布端口，结果记入 `x-rustfs-topology`。端点缺失或记录的源平台不符时，在任何演练资产创建前拒行。

**只解析经记录摘要认证的原始 index 字节。** `resolve_index_platform()` 要求格式合法且一致的 index 摘要，并在解析前核对 `sha256(raw_index_bytes)` 等于记录摘要（否则 `MANIFEST_INDEX_MISMATCH`）。它只选择显式标记 Linux 且匹配 `amd64` 或 `arm64` 的子描述符（`x86_64`/`aarch64` 会规约）。目标子 manifest 缺失时，在恢复或克隆前以 `MANIFEST_PLATFORM_MISSING` Fail-Closed。显式回退为 `migrate import --intent=drill ... --map-image <repo>@sha256:<64 位十六进制>`（空格或 `=` 形式）；浮动标签、非法仓库名、尾随换行及其他非钉定引用均以 `MAP_IMAGE_INVALID` 拒行。选中的镜像与重写后的端点环境实际驱动 `verify-clone`，而非仅作为返回证据。普通演练 CLI 会从归档头读取可选的 index/拓扑元数据，`--passphrase-file` 则沿用现有 `0600` 密钥文件通道。

**`internal: true` 子网上的内网演练。** `run_intranet_drill()` 要求探针明确给出 `public is False` 与 `internal is True`；缺探针、非布尔真值或公网连通结果分别以 `DRILL_NETWORK_PROBE_REQUIRED` 或 `DRILL_NETWORK_NOT_ISOLATED` 拒行。拓扑与 index 认证在打开归档之前完成。演练执行与返回的 `intranet.compose` 使用同一份生成配置：`MEGA2_OFFLINE=1`、无发布端口、仅内部网络。策略或平台检查失败会经演练账本收尾，不保留恢复结果。

**目标端 `external` 私有 CA 延续与可恢复叶证书发布。** `verify_target_external_ca()` 要求 `ca/ca.crt` 与 `0600` 的 `ca/key.pem` 配对、证书具备有效 `CA:TRUE`，且目录内没有第二把密钥。随后 `dl_target_leaf_cert issue-target-leaf --ca-dir <ca> --out-dir <leaf> --bind <ip> [--dns <hostname>] [--days <n>]` 经真实 TLS 分发器签发并校验 397 天 SAN 叶证书。DNS 只接受一个主机名，拒绝 SAN 列表。操作对输出代际加锁、拒绝 CA/输出别名、校验暂存证书对，再以可回滚的目录交换发布；暂存或发布失败均保留既有 `server.crt` 与 `key.pem`。`certificate_remaining_days()` 报告叶证书余期。CA 续期阈值与公网信任根切换由 `DL-150` 交付；`migrate prepare-target` 归 `DL-112`，`migrate revoke-cutover` 与 `migrate cutover` 归 `DL-154`，本卡不开放这些门。

#### 目标 CA 剩余 398 天下限、多密钥冲突与免 `ca.crt` 的系统信任根模式（DL-150）

**续期以 CA 余期 398 天为下限。** `issue_target_leaf_cert()` 在创建叶证书目录之前调用 `target_ca_preflight()`。该钩子先拒行多密钥冲突，再复验配对，然后用 `certificate_remaining_days()` 度量该 CA。余期不足 `TARGET_CA_MIN_DAYS = 398` 天即以 `TLS_CA_RENEWAL_BLOCKED` 拒行，因此 397 天 CA 的叶证书写出字节数为 0。返回状态仍携带 `key`，通过下限的 CA 才能签发 397 天叶证书。

**第二把私钥即硬冲突。** `target_ca_key_conflicts()` 报告 `ca/key.pem` 之旁的任何额外私钥，包括以 `backup.pem`、`extra.pem` 等无关文件名存放的真实密钥、追加在 `key.pem` 内的第二段密钥，以及 `ca.key`、`server.key` 等已识别密钥文件名。检测读取 PEM 私钥块，因此只含证书的 `ca.pem` 不会被当成密钥。冲突在任何叶证书写出前以 `TLS_CA_KEY_CONFLICT` 拒行。`ca/key.pem` 自身仍须为精确 `0600`。

**目标自备公网证书者改走系统信任根。** 目标没有 `ca.crt` 时，`target_external_tls_mode(cert_file=…, key_file=…, bind=…, dns=…)` 校验精确 `0600` 密钥与证书配对、`-checkend 0`、绑定 IP SAN 与 DNS SAN，再对照宿主信任库校验叶证书。完整链 `server.crt` 会先拆分：叶证书参与校验，中间证书经 `-untrusted` 传入，宿主根证书仍是权威。宿主信任库拒收的证书以 `TLS_CHAIN_INVALID` 拒行。已存在但缺少 `ca.crt` 的 CA 目录属于不完整私有 CA，以 `TLS_CA_INCOMPLETE` 拒行，不会回退。返回的 `trust: "system"` 模式不会把私有 CA 的 `-CAfile` 带进校验。

**`migrate prepare-target` 维持禁闭。** 公开入口在 `MIGRATE_TARGET_CLI_OPEN` 为假时由 `migrate_gate_refusal_code()` 以 `MIGRATE_TARGET_NOT_YET_ENABLED` 拒行。`prepare_target_preflight()` 是额外助手，也会在任何目标 TLS 动作之前拒行该禁闭快照；调用方传入 `gate_open=True` 也不能打开它。公开 CLI 并不靠该助手把门。`migrate revoke-cutover` 与 `migrate cutover` 分别维持禁闭至 `DL-112` 与 `DL-154`。跨平台 `.orb.local` 重写、同 index 架构锁定与内网演练仍沿用本卡所依赖的 `DL-53` 契约。

#### `revoke-cutover` 与 `--abandon` / `wipe --confirm-wipe` 退出 `REVOKED`（DL-96）

**只有 `PENDING` 可以撤销。** `revoke_cutover()` 在双锁之前和锁内都调用 `inspect_local_write_authority(manifest, "migrate_revoke_cutover", read_only=True)`。`OP_MATRIX` 与 `op_state_refusal()` 只在 `PENDING` 且没有 `active_grant` 时放行该操作。其他状态，包括已经持久化的 `REVOKED`，以 `AUTHORITY_STATE_BLOCKED` 拒行，清单写出字节数为 0。目录同步仍未完成的 `REVOKED` 以 `TARGET_REVOKE_INCOMPLETE` 拒行，并保留回执。

**`REVOKED` 以零代际递增落盘，并写出源端可读的回执。** 锁内目标从 `0600` 的 `revoke-secret.json` 重算两份承诺。密钥若属于另一个 challenge 或 target，以 `REVOKE_SECRET_MISMATCH` 拒行。随后写出 `revoke-receipt.json`（`0600`，schema `mega2.revoke-receipt.v1`），其中含 `target_id`、`target_challenge`、`revoke_secret`，以及源端承诺 `SHA256("revoke:" || target_id || ":" || target_challenge || ":" || revoke_secret)`。密钥只留在该 `0600` 文件中，不打印到标准输出。然后 `commit_target_revoked()` 经 `sync_manifest_durable()` 写入 `challenge_state="REVOKED"` 与 `target_revoke` 记录。`generation` 从磁盘原样复制，因此这次转换不会递增代际。若提交失败时清单仍是 `PENDING`，本次写出的回执会被删除。若 `os.replace` 已经发布 `REVOKED` 而目录同步随后失败，回执保留，两个退出入口都拒行，直到持久化完成对账。

**`--abandon` 与 `wipe --confirm-wipe` 是持久 `REVOKED` 的洁净出口。** 两者都进入 `exit_revoked()`。该路径拒绝 `revoking`、`revoke_pending`、`revoke_unfreezing` 以及任何未完成的目录同步（`TARGET_REVOKE_INCOMPLETE`），拒绝 `REVOKED` 以外的任何状态（`TARGET_NOT_REVOKED`，因此 `PENDING` 与 `committing` 不能绕过撤销），并且 `wipe` 必须带 `--confirm-wipe`（`WIPE_CONFIRM_REQUIRED`）。锁内重新加载清单、重复这些检查，并调用 `inspect_local_write_authority(..., "wipe", read_only=True)`，使冲突的 `active_grant` 或 authority root 不一致在任何删除之前被拒行。`--abandon` 随后删除本地撤销密钥与回执，并提交洁净单机状态。`wipe --confirm-wipe` 还会删除 `target_prepare.assets` 记录的以及调用方提供的全部测试栈资产。洁净提交会清除 `target_prepare`、`target_revoke`、`source_grant_key_sha256` 与 `active_grant`，`generation` 保持不变。删除密钥或回执时的权限失败应答 `TARGET_WIPE_PERMISSION_DENIED`；资产删除失败应答 `DRILL_ASSET_REMOVE_FAILED`。此后 `target_revoke_residue_total()` 为 0。从 `REVOKED` 做普通 `prepare-target` 不是洁净退出：公开 CLI 仍然禁闭，本卡也不把它当作 `--abandon`。

**公开 CLI 维持禁闭。** `migrate revoke-cutover` 继续应答 `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED`，`migrate prepare-target` 继续应答 `MIGRATE_TARGET_NOT_YET_ENABLED`。两者在 `DL-112` 成对开放。`app.py` 登记 `revoke-cutover --wipe` 与 `--confirm-wipe`，因此公开入口返回的是禁闭门，而不是未知参数拒行。

#### `revoke_history` 留存原 `challenge`（DL-151）

**每次合法退出都追加回执绑定的 challenge。** 任一退出在删除任何文件之前，`exit_revoked()` 先校验 `revoke_history`，读取 `0600` 回执，核对其摘要与 `target_revoke.receipt_sha256`，并要求 `target_prepare.challenge` 等于回执中的 `target_challenge`。缺少已准备的 challenge 以 `REVOKE_HISTORY_MISSING` 拒行。被改写的 challenge、摘要不符或畸形历史分别以 `REVOKE_RECEIPT_MISMATCH` 或 `REVOKE_HISTORY_INVALID` 拒行，回执、密钥、已记录资产和清单字节都保持原样。此后 `commit_target_clean()` 才在把目标写回 `clean` 的同一次持久写入中追加一条 `revoke_history`（`seq`、`challenge`、`mode`、`revoke_commit`、`at`）。`prepare-target --abandon` 记录 `mode: "abandon"`，`wipe --confirm-wipe` 记录 `mode: "wipe"`。较早的条目按原顺序保留，后一次退出不会覆盖它们。两个出口都会删除 `revoke-secret.json` 与 `revoke-receipt.json`，因此提交之后，清单上原 challenge 的留存副本就是 `revoke_history`。

**公开 CLI 维持禁闭。** `migrate prepare-target` 继续应答 `MIGRATE_TARGET_NOT_YET_ENABLED`，`migrate revoke-cutover` 继续应答 `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED`，直至 `DL-112`。

#### Stage 3 committing、单向删除与免 TTL 重入（DL-54）

**重启先校验目标并再同步，再做不可逆动作。** `enter_stage3()` 取得双锁后，先确认清单与锁定的 authority root 属于同一目标，并在再同步或删除前校验现存 secret 的 target 与 challenge。对于已为 `committing` 或 `COMMITTED` 的 schema 清单，使用 `sync_manifest_durable(path, None)` 对账，`authority_tx_id` 不会第二次递增，`generation` 保持不变。随后才单向删除 `revoke_secret`；secret 已不存在时保持幂等。

**先落盘 committing，再删 secret。** 锁内核验授权 TTL 与已持久化 5 元组。旧清单暂存 `authority_tx_id + 1`；schema 清单由 `sync_manifest_durable` 完成这一次递增。只有磁盘确认 `committing`、预期事务号、`generation` 且不存在待同步标记后，才执行单向删除。匹配的后续重入在重新验签后豁免 TTL；绑定或 secret 不匹配则在不改动任何文件的情况下失败关闭。进入 committed 后，`revoke_cutover` 应答 `CUTOVER_COMMITTED`。

**两种写入标记都可恢复。** 目标仍是 `PENDING` 时若 `os.replace` 失败，旧 post-deploy 标记与 `.manifest-sync-pending` 都会清理，旧清单和 secret 保留，`revoke-cutover` 仍可执行。若 `committing` 已落盘而目录同步失败，标记和 secret 留待重启再同步。硬 kill 在 replace 前留下的孤立标记，会在 Stage 3 或 `revoke_cutover` 的权限检查前于双锁内完成恢复，不会创建第二个事务。

**切主 CLI 维持禁闭**，直到 `DL-154`。`migrate authorize-cutover`、`migrate import --intent=cutover` 与 `migrate cutover` 维持 `MIGRATE_CUTOVER_NOT_YET_ENABLED`。后续 `promotable` 到 `COMMITTED` 的切换由 `DL-98` 交付。

#### `REVOKED` 持久重入、`--reprepare`、`committing`/`COMMITTED` 边界与配对目标解锁（DL-112）

**固定落盘的 `REVOKED` 记录即重入判据。** `revoke_cutover()` 先对 `committing` 或 `COMMITTED` 目标以 `CUTOVER_COMMITTED` 拒行。目录同步仍未完成、`0600` 回执缺失，或回执与 `target_revoke.receipt_sha256` 不一致时，`REVOKED` 目标可以重入。`reissue_revoke_receipt()` 用本地密钥重建同一份源端可读回执（`target_id`、`target_challenge`、`revoke_secret`，以及 `SHA256("revoke:" || target_id || ":" || target_challenge || ":" || revoke_secret)`），在发布前核对已记录摘要，并且只在回执持久之后才清除同步标记。异包回执以 `REVOKE_RECEIPT_MISMATCH` 拒行并保留标记，因此删掉该文件后重试仍会补发。重入不二次提交，也不递增 `generation`。回执已经匹配的持久 `REVOKED` 目标再次撤销应答 `AUTHORITY_STATE_BLOCKED`。密钥只留在 `0600` 回执中，不打印。

**`--reprepare` 生成全新 `challenge` 并作废旧回执。** 对 `REVOKED` 做普通 `prepare-target` 以 `TARGET_REPREPARE_REQUIRED` 拒行。`--reprepare` 只接受持久 `REVOKED`，在锁前与锁内检查写权和残留围栏，指纹不一致时以 `SOURCE_GRANT_KEY_MISMATCH` 拒行。它先暂存下一份 `0600` 密钥，再经 `sync_manifest_durable()` 提交带新挑战的 `PENDING`，把旧 `revoke_commit` 记入 `invalidated_receipts`，发布新密钥，然后才删除旧的 `revoke-receipt.json`。`generation` 保持不变。新挑战落盘后若目录同步失败或进程退出，重试 `--reprepare` 会保留已提交挑战、为该挑战发布密钥并作废旧回执。绑定旧挑战的授权或票据在挑战被替换后不再适用；本地回执文件被删除，`invalidated_receipts` 记录旧承诺。`committing`、`COMMITTED` 与普通 `PENDING` 以 `WRITE_AUTHORITY_FENCED` 拒绝 `--reprepare`，且不写一个字节。已开放的准备或撤销路径遇到 `--dry-run` 时，在任何写入之前以 `DRY_RUN_FORBIDDEN` 拒行。

**配对的目标 CLI 一并开放。** 本快照中 `MIGRATE_TARGET_CLI_OPEN` 与 `MIGRATE_REVOKE_CUTOVER_CLI_OPEN` 为真。公开分派为准备、`--reprepare`、`--abandon`、`--wipe --confirm-wipe` 与 `revoke-cutover` 解析 `MEGA2_DEPLOY_DIR/secrets/<project>/` 下的现役清单。即使未设置 `MEGA2_PROJECT`，也会找到唯一的现役清单；清单只存在于另一个项目时以 `TARGET_PROJECT_MISMATCH` 拒行，而不是报告零写预检。指纹合法且尚无目标清单时，公开入口打印 `PREPARE_TARGET_PREFLIGHT` 并以 0 退出。缺少指纹仍答 `SOURCE_GRANT_KEY_REQUIRED`。无目标的撤销应答 `REVOKE_TARGET_REQUIRED`，绝非 `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED`。现役 `COMMITTED` 目标应答 `CUTOVER_COMMITTED`。内部 `migrate_import_cutover` 在目标挑战为 `REVOKED` 时仍答 `TARGET_REVOKED`。`migrate authorize-cutover` 与 `migrate cutover` 维持 `MIGRATE_CUTOVER_NOT_YET_ENABLED` 至 `DL-154`。

#### `--intent=cutover`：三路公钥锚定、分帧快照/MAC 重算与 Ed25519 十字段回执验签（DL-23）

**`REVOKED` 在任何归档处理之前答 `TARGET_REVOKED`。** `cutover_import_authority()` 调 `inspect_local_write_authority(manifest, "migrate_import_cutover", read_only=True)`。被撤销的目标挑战返回内部 `TARGET_REVOKED`。同一只读检查仍放行 `migrate_import_cutover` 已列状态（`clean`、`active`、`PENDING`、`committing`、`COMMITTED`），且不写清单一个字节。缺少目标清单时答 `CUTOVER_MANIFEST_REQUIRED`。

**三路公钥锚在验签之前执行。** `authorize_cutover()` 写出生产回执：10 个签名字段，外加 `signature_hex`、`source_grant_pubkey_pem`、`source_grant_key_sha256`、`receipt_sha256` 与 `bundle_kind`。签名覆盖 `b"mega2-cutover-grant-v1\x00" || canonical(10 字段)`。`prepare_target()` 与 `--reprepare` 落盘 `source_grant_key_sha256`、`pinned_source_grant_key_sha256` 与 `target_prepare.source_grant_key_sha256`。`target_grant_pin()` 强制要求已命名的 `pinned_source_grant_key_sha256`（缺少该字段的旧记录须先重新 prepare），并要求 `source_grant_key_sha256` 与 `target_prepare.source_grant_key_sha256` 两处副本都等于它。`archive_grant_anchor()` 解码归档头 `source_grant_pubkey_pem`，并要求推导指纹等于头部 `source_grant_key_sha256`。`assert_three_way_pubkey_anchor()` 再要求回执 PEM 指纹、目标钉与归档指纹为同一值。缺少归档公钥、缺少钉或首个分歧处以 `PUBKEY_ANCHOR_MISMATCH` 拒行。`run_cutover_import()` 在 `verify_cutover_grant()` 之前做该锚定，因此即使签名同时损坏，掉包公钥仍先被拒。

**长度分帧快照与流式 `payload_mac` 重算。** `stream_decrypt_with_payload_mac()` 按 `SHA-256(u32be(len(hdr)) || canonical_header || master_salt || enc_salt || raw_ciphertext)` 重算 `final_snapshot_sha256`，与存储摘要不符时答 `BUNDLE_SNAPSHOT_MISMATCH`。随后重算外层 `HMAC-SHA256`，不采信存储 MAC，失配答 `BUNDLE_MAC_MISMATCH`。`drill` 包答 `CUTOVER_BUNDLE_REQUIRED`。`openssl_decrypt_updating()` 按 `CUTOVER_PAYLOAD_CHUNK` 读取解密管道，每到一块就同步更新载荷 `HMAC-SHA256` 与载荷 SHA-256；仅在 openssl 以 0 退出后，才把 MAC 与头部 `payload_mac` 比较（失配 `BUNDLE_PAYLOAD_MAC_MISMATCH`）。用同钥同口令封签的另一份载荷替换密文者，会在该签名绑定边界被拒。已签名授权的 `final_snapshot_sha256` 还必须等于重算快照（`GRANT_CROSS_FIELD_MISMATCH`）。`cutover_preflight_digest()` 分帧绑定归档种类、重算快照与载荷 SHA-256；所给摘要不符时以 `CUTOVER_PREFLIGHT_MISMATCH` 在任何写入之前拒行，清单与任何 `promotable` 绑定保持逐字节不变。权限判定与钉取自同一份清单快照。随后 `_reload_cutover_snapshot()` 重读清单，并把该快照的每一项判定输入逐项比对：`challenge_state`、`generation`、`active_grant`、两处持久钉、完整 `target_prepare` 记录与完整 `cutover_binding` 记录。归档读取之后，若目标已变为 `REVOKED` 则答 `TARGET_REVOKED`；任何判定输入发生移动（仅绑定变化或仅一枚钉变化也算）即答 `GRANT_CROSS_FIELD_MISMATCH`，且不再写入。持久化任何绑定之前还会再次执行最终权限检查。

**以 TTL 为界的离线 `ed25519_stdlib` 十字段验签。** `verify_cutover_grant()` 接受 DL-36 回执形态，对缺字段回执报 `GRANT_FIELDS_INCOMPLETE`，对未知多余字段或 `expires_at_utc` 不晚于 `issued_at_utc` 报 `GRANT_FIELDS_INVALID`，对长度不对或验签失败报 `GRANT_SIGNATURE_INVALID`，所用为 `ed25519_stdlib.py` 中的 RFC 8032 实现。TTL 以 `issued_at_utc` 与 `expires_at_utc` 判定：逾期回执答 `GRANT_EXPIRED`，早于签发时刻则答 `GRANT_NOT_YET_VALID`。因此 `PENDING` 态收到逾期票据答 `GRANT_EXPIRED` 且不写任何字节。`revoke_commit_for()` 与 `prepare_target()` 返回唯一文档化承诺 `SHA256("revoke:" || target_id || ":" || target_challenge || ":" || revoke_secret)`，与源端 `verify_revoke_receipt()` 使用的 `derive_revoke_commit()` 为同一推导，因此同一授权可先后通过导入校验与源端 `--revoke-receipt` 校验。`local_cross_end_record()` 从归档头（`source_deployment_id`、`source_generation`、`final_snapshot_sha256`）、`target_prepare`（`target_id`、`target_challenge`）与本地 `revoke-secret.json` 承诺（`revoke_commit`）构造比对记录。`grant_tx_id` 在已有绑定时取绑定值，否则取已验签回执。调用方传入的记录不能替换该本地记录。`assert_cross_end_fields_match()` 比对 7 项跨端字段，冲突时 `GRANT_CROSS_FIELD_MISMATCH` 指明字段。

**切主 CLI 维持禁闭。** `migrate import --intent=cutover` 与 `migrate authorize-cutover` 维持 `MIGRATE_CUTOVER_NOT_YET_ENABLED` 至 `DL-154`。内部验签路径已接到 `migrate import cutover` 分派目标，禁闭门控仍先执行。`migrate prepare-target` 与 `migrate revoke-cutover` 保持 `DL-112` 已开放的状态。

#### 首次受理 5 元组绑定、`DEP-DL-07` 重绑与 `promotable` 装载（DL-97）

**首次受理落盘 5 元组。** `accept_cutover_binding()` 先取得与预配、撤销相同的双锁，在锁内重载清单，经 `target_grant_pin()` 要求已落盘的源授权钉，并把清单中的副本一并交给 `assert_three_way_pubkey_anchor()`，按预配的 `target_id` 与 challenge 核验已签名授权，再经 `sync_manifest_durable()` 写入 `cutover_binding`：`grant_tx_id`、`issued_at_utc`、`expires_at_utc`、`receipt_sha256` 与 `promotable_id`。`generation` 保持不变，清单维持 `0600`。同一元组的再次受理是重入，不写字节，会再次比对重载后的元组，且只在 pending 标记消失后才确认成功。任一字段不同则以 `GRANT_CONFLICT` 拒行，清单字节不变；经 `run_cutover_import()` 时，`grant_tx_id` 冲突也先报 `GRANT_CONFLICT`，早于通用的跨端失配。只有缺失或显式为 `null` 的 `cutover_binding` 才允许首次受理：空对象或非对象在清单校验时报 `MANIFEST_CORRUPT`；任何非空但不是完整五字段元组的记录（旧的小字段形态、任一字段被置空、或绕过加载的记录）报 `CUTOVER_BINDING_MALFORMED`，不重写任何字节，也绝不可能被当作首次受理而被替换。`REVOKED` 目标在写入绑定之前答 `TARGET_REVOKED`。锁被占用时答 `TARGET_LOCKS_BUSY`，未钉定或钉定分歧的清单答 `PUBKEY_ANCHOR_MISMATCH`，逾期或伪造的授权答 `GRANT_EXPIRED` 或 `GRANT_SIGNATURE_INVALID`。`--reprepare` 在写入新 challenge 的同一次耐久提交里，把旧 `cutover_binding` 退入 `cutover_binding_history`；仍携带旧 challenge 的授权答 `GRANT_CROSS_FIELD_MISMATCH`。另外两条 `REVOKED -> clean` 出口通过共享的 `retire_cutover_binding()` 同样退场：`--abandon` 与 `wipe --confirm-wipe` 在那一次耐久写入里清空现行槽位并把旧元组追加到 `cutover_binding_history`，因此重新 `prepare-target` 之后，下一张授权（`grant-0002`）的首次受理会成功，而不会被拿去与已撤销 challenge 的元组比对。目录 sync 失败——以及首次发布时的裸 `OSError`——答 `MANIFEST_SYNC_PENDING`，不再以回溯形式泄漏，且对旧的 fixture 清单与当前的 `schema_version` 清单一视同仁（清单层的 `MANIFEST_DIR_SYNC_PENDING` 在该绑定边界被归一化）；标记会保留到对账成功，重入同样映射该失败，且只在标记消失后才恢复。若第二把锁无法打开或无法获取（`TARGET_LOCK_UNAVAILABLE`、`TARGET_LOCKS_BUSY`），`acquire_dual_locks()` 会回卷它已经打开的每个描述符，因此被拒绝的受理绝不会让 `authority.lock` 留在本进程手里，同一进程内的重试也会成功。调用方提供 `promotable_id` 时，`run_cutover_import()` 仅在 DL-23 预检成功之后执行该绑定，并把驱动的 `authority_root` 一并传入，因此即使清单与权限目录分处两个目录，该绑定仍取得与预配、撤销同一把 `authority.lock` 与清单锁。

**`DEP-DL-07` 先于 verify-clone。** 含 `pg-physical-identity.json` 且无重绑支持的归档，在任何 verify-clone 事件之前报 `MEGA2_IDENTITY_REBIND_UNSUPPORTED`。成员列表只物化一次，一次性迭代器不能把身份文件藏掉。桩记录 `primitive=rebind-storage-identity`，它指的是尚待交付的 `DEP-DL-07` 原语：目前并非既有 `mega2` 命令，且 `real_positive=false`（真实正例仍属 `DEFER-DL-04`）。支持具备时，`gc06_rebind_stub()` 记录 `--target-server-address` 检查（`stub=GC-06`），然后才记录隔离子网克隆及 `DL-152` 的存活事件。物理绑定归档若无地址，答 `TARGET_SERVER_ADDRESS_REQUIRED`，且不记录 verify-clone 事件。本卡的 `begin_cutover_verify_clone()` 只构建 Stage 1 编排字典，并不启动容器。克隆编排保持 `internal: true`，不发布端口，并设置 `MEGA2_OUTBOX_DISABLED=1`。该环境变量只是部署提示：`mega2` 并无 outbox 禁用门控，因此它不构成 outbox 证明。内部网络名为 `cutover-<verify_clone_id>`，调用方提供的 `verify_clone_id` 必须是单一规范 Compose 安全词元（`[a-z0-9][a-z0-9_-]{0,62}`，仅小写，因为 `cutover-<id>` 即 Compose 项目名），否则答 `VERIFY_CLONE_ID_INVALID`。合法 id 上该派生是恒等映射，因此两个不同 id 不再塌缩到同一条子网（`verify.a` 被直接拒绝，而不会与 `verify-a` 同时答 `cutover-verify-a`），Stage 1 与 Stage 2 仍复用完全相同的键。

**`promotable` 装载可写且与源锚隔离。** 业务文件落到可写的 `/var/lib/mega2`（目录 `0755`，文件 `0644`）。源 `.mega2-authority.json` 只复制到 `provenance/source-authority-anchor.json`。装载拒绝重叠的源与目标根——包括目标嵌在源内与源嵌在目标内（`PROMOTABLE_ROOTS_OVERLAP`）——也拒绝已存在的目标且不删除它。文件先写入目标父目录下独占预留的 `0700` 暂存目录（`tempfile.mkdtemp`），因此不会复用或删除其他尝试的暂存树，且仅在本尝试拥有该目录之后才开始清理；暂存被拒答 `PROMOTABLE_STAGE_FAILED`。发布使用原子的不替换改名（macOS 为 `renamex_np(..., RENAME_EXCL)`，Linux 为 `renameat2(..., RENAME_NOREPLACE)`），因此已存在或并发创建的目标——即使是空目录——都答 `PROMOTABLE_TARGET_EXISTS` 且不被触碰；若主机 libc/文件系统两者都不提供，则以 `PROMOTABLE_PUBLISH_UNSUPPORTED` 失败即拒，而不会暴露空目标目录，也不会把竞争者刚创建的目录改名覆盖。源内符号链接答 `PROMOTABLE_SYMLINK`，第二个源锚答 `PROVENANCE_ANCHOR_DUPLICATE`。缺少源锚答 `PROVENANCE_ANCHOR_REQUIRED`，且不留下目标。装载保持 `outbox_started` 为假。`assert_promotable_outbox_disabled()` 用真实哨兵 `SELECT` 读取 `cl_webhook_outbox`，并按真实的 `CHECK (state IN ('pending', 'leased', 'delivered', 'dead_letter'))` 状态判定返回行：未变化的 `pending`、`delivered`、`dead_letter` 行（包含 `attempt_count > 0` 的重试行）属于合法的已恢复数据，而活动租约（`state = 'leased'` 或非空 `lease_owner`）以及该约束之外的状态答 `PROMOTABLE_OUTBOX_FORBIDDEN`。装载自身的证明是覆盖每一行的前后哨兵摘要，它能捕获任一单次快照都看不见的 epoch 前进（`pending` 的 `lease_epoch` 0 → 1）；缺失快照或哨兵发生变化同样答 `PROMOTABLE_OUTBOX_FORBIDDEN`。前后证明在暂存目录发布之前执行，故失败的证明不留下目标，重试也不会看到半发布的目标。Stage 1 与 Stage 2 复用同一个 `verify_clone_id` 与同一条派生子网。`DL-152` 的存活与销毁前后租约助手（`run_cutover_liveness()`、`prove_lease_across_destroy()`）已在本基线交付，用于守住销毁前后 `outbox == 0` 变更；本卡既不启动克隆，也不做销毁前后的实况租约比对，且绝不假设 `ssl_reject_handshake`。

**切主 CLI 维持禁闭。** 带归档的 `export --intent=cutover`、`authorize-cutover`、`import --intent=cutover` 与 `cutover` 仍答 `MIGRATE_CUTOVER_NOT_YET_ENABLED`，直至 `DL-154`。

#### `prepare-target --source-grant-key-sha256`、`PENDING`/`REVOKED` 写拦截与内部 `TARGET_REVOKED`（DL-75）

**进入 `PENDING` 之前先过双锚。** `prepare_target()` 拒收空指纹（`SOURCE_GRANT_KEY_REQUIRED`）、格式不合法的摘要（`SOURCE_GRANT_KEY_INVALID`，须为 64 位小写十六进制），以及参数、清单中已记录指纹与实测授权密钥指纹之间的任何不一致（`SOURCE_GRANT_KEY_MISMATCH`）。这些检查发生在写入清单与权威目录之前。若提供 Docker 驱动，`inspect_local_write_authority(..., read_only=True)` 还会核验双权威锚。

**双锁之内经 `sync_manifest_durable` 落盘 `PENDING`。** `prepare_target()` 先取 `authority.lock` 与清单锁（占用时 `TARGET_LOCKS_BUSY`），在锁内重载清单，先写出 `0600` 的 `revoke-secret.json`，再经 `sync_manifest_durable()` 提交 `challenge_state="PENDING"` 及 `source_grant_key_sha256` 与 `target_prepare` 记录（`target_id`、`challenge`、指纹、时间戳）。`generation` 保持不变。`PENDING` 提交失败时删除本次写出的秘密。若清单已是 `PENDING` 但秘密缺失，则按已记录的 challenge 补写秘密；对已完整的 `PENDING` 目标再次预配应答 `WRITE_AUTHORITY_FENCED`。

**`0600` 的 `revoke_secret` 与其 `revoke_commit`。** `write_revoke_secret()` 先暂存 `revoke-secret.json`（`0600`，模式 `mega2.revoke-secret.v1`，含 `target_id`、`challenge` 与 32 字节 `revoke_secret`），原子替换并对权威根 `fsync`。权限失败应答 `REVOKE_SECRET_PERMISSION_DENIED`。释放锁后调用方得到 `revoke_commit = framed_sha256(domain, target_id, challenge, revoke_secret)`。秘密本身不返回。

**`PENDING` 与 `REVOKED` 阻断一切常规写。** `inspect_local_write_authority()` 对 `deploy`、`start`、`rebuild`、`backup`、`restore`、`update` 在 `PENDING` 或 `REVOKED` 态报 `WRITE_AUTHORITY_FENCED`，且该路径不写清单一个字节。内部操作 `migrate_import_cutover` 在目标挑战为 `REVOKED` 时报 `TARGET_REVOKED`。`migrate_prepare_target` 仍自 `clean`、`active` 与 `REVOKED` 放行。

**公开 CLI 维持禁闭。** `migrate prepare-target` 仍答 `MIGRATE_TARGET_NOT_YET_ENABLED`，`migrate revoke-cutover` 答 `MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED`，`migrate cutover` 答 `MIGRATE_CUTOVER_NOT_YET_ENABLED`。这些禁闭码在 `DL-112` 与 `DL-154` 之前始终先于任何预配或撤销动作。

#### 同一验证克隆的验活与 outbox 租约（DL-152）

**DL-16 与 DL-30 共用一个已启动的验证克隆。** `begin_cutover_verify_clone()` 仍然只构建 Stage 1 编排字典。`run_cutover_stage12()` 经注入的 `start_clone` 驱动启动该克隆，再在同一个 `verify_clone_id` 上调用 `run_cutover_liveness()`。DL-16 对克隆派生的 core 目标运行 `clone_core_probes()`，并拒绝缺失传输或现网 `:9000` 目标。DL-30 经克隆绑定的 connector 运行 `tls_gateway.external_probe()`，并要求克隆渲染后的 nginx 配置以 TLS 监听、对错误 Host 返回 `421`。握手参数会被接受但忽略，因此验活不依赖 `ssl_reject_handshake`。从未启动的克隆、失败的探针、不是 `421` 的错误 Host，或不同的克隆 id，分别以 `VERIFY_CLONE_LIVENESS` 或 `VERIFY_CLONE_ID_DIVERGED` 拒行。

**Stage 1 与 Stage 2 销毁前后 outbox 租约不变。** 每一阶段，`run_cutover_stage12()` 读取 promotable 库 `cl_webhook_outbox` 的 `id`、`state`、`lease_owner`、`lease_epoch`、`lease_expires_at` 与 `attempt_count`，启动共用克隆，跑两路探活，再经 `destroy_clone` 销毁该克隆，并要求销毁证据绑定同一个 `verify_clone_id`。销毁后的租约快照必须等于启动前的快照。租约变化答 `OUTBOX_LEASE_CHANGED`。缺失或失败的销毁答 `VERIFY_CLONE_TEARDOWN_FAILED`。该语句是只读 `SELECT`，只读取上述列。该证明守住 `outbox == 0` 变更，且不假设 `ssl_reject_handshake`。

**三个切主 CLI 维持禁闭直到 DL-154。** 在该卡之前，带归档参数的 `export --intent=cutover`、`authorize-cutover`、`import --intent=cutover` 与 `cutover` 仍应答 `MIGRATE_CUTOVER_NOT_YET_ENABLED`。

#### promotable 切换与 COMMITTED 提交（DL-98）

**只有 committing 之后才把 promotable 切为现役。** `activate_promotable()` 取得双锁后，先完成或拒绝未完成的 Stage 3 证据。待同步标记经 `complete_pending_sync()` 对账。仍留着 `revoke_secret` 时答 `STAGE3_RECOVERY_REQUIRED`，并且不会调用重绑定或启服。早于 `committing` 的状态答 `PROMOTABLE_NOT_COMMITTING`，也不会把 `promotable_active` 写成真。

**先切换已绑定载荷，再提交 COMMITTED。** 激活读取 `cutover_binding.promotable_id`，要求 promotable 载荷位于 `/var/lib/mega2`，并把该载荷复制到另一个现役根。缺少载荷答 `PROMOTABLE_PAYLOAD_REQUIRED`。切换失败答 `PROMOTABLE_SWITCH_FAILED`。可选的 `start` 回调收到切换后的现役载荷路径，因此可以观察到哪一份载荷成为现役。

**正式地址在外部动作之前落盘。** 空白或仅含空白的地址答 `OFFICIAL_ADDRESS_REQUIRED`。目标仍为 `committing` 时先写入预定的 `official_address`。之后若用另一个地址重试，答 `OFFICIAL_ADDRESS_MISMATCH` 且不会启服。`rebind(official_address)` 必须返回 DL-136 的 `final_production_rebind` 形状：归档没有物理绑定时 `required: False` 有效；否则 `target_server_address` 必须等于正式地址。缺少重绑定、`rebind=None` 或证据不完整时答 `OFFICIAL_REBIND_MISSING`。

**COMMITTED 经持久同步落盘，然后才启服。** 重绑定之后，`sync_manifest_durable` 写入 `challenge_state=COMMITTED`、`official_address`、`promotable_active=true`、现役载荷路径以及 `active_grant=null`。清单维持 `0600`。此后才调用可选的最终 `start`。replace 失败或目录同步失败答 `COMMITTED_SYNC_PENDING`，并且不会启服。重入会再同步已持久的 COMMITTED 记录，从磁盘报告地址与现役标志，并可以补做尚未完成的启服。成功路径上 `missing_rebinds` 为 0。

**本卡不递增 generation。** 首次 COMMITTED 提交与再次重入都报告 `bumped=0`。正式地址若被改掉，重入答 `OFFICIAL_ADDRESS_MISMATCH`；磁盘记录缺少现役标志或已存地址时答 `COMMITTED_INCOMPLETE`。唯一的 generation 递增、目标重签与生产 nginx 属于 `DL-153`。生产 outbox、新主日常写与三个切主 CLI 维持禁闭直到 `DL-154`。

#### 目标重签、generation 递增与生产 nginx（DL-153）

**重签绑定目标，且只发生在 committing 已确认之后。** `resign_after_committing()` 取得双锁，先确认清单、authority root 与现有 authority 身份属于同一目标；同步标记未解决时，在替换任何文件前拒行。它写入模式 `0600` 的 `.mega2-authority.json`，签名覆盖 `mega2-authority-v1`，保留 `deployment_id`、项目、authority root 与当前 generation。`source_grant_key_sha256` 标识源端授权，绝不与目标 seed 比较；只有记录的 `target_grant_key_sha256` 必须与目标签名者公钥指纹一致。提交中断后的重试会重新签名，而不是返回陈旧的假成功。`provenance/source-authority-anchor.json` 前后按字节比较且保持不变；缺少源锚答 `PROVENANCE_ANCHOR_MISSING`，不写任何文件。

**覆盖文件同样加锁、绑定目标并要求持久状态。** `write_pinned_images_override()` 要求清单项目与请求项目一致且 committing 已确认，写入模式 `0600` 的 `pinned-images-override.yml`：项目专有的 `mega2-active/...:current` 引用、由 `x-mega2-image-id` 保留的不可变镜像 ID，以及每个服务的 `pull_policy: never`。镜像 ID 必须恰为 `sha256:` 加 64 位小写十六进制；多行或未打标签的值一律拒收。待同步、项目不符或锁忙均使现有产物逐字节不变。文件不出现 `:latest`。

**cutover_committed 经持久写入器只把 generation 加一。** `commit_cutover_committed()` 先完成孤立的待同步，再经 `sync_manifest_durable` 把 `generation` 设为提交前加一。schema 重入不再创建第二个事务并报告 `bumped=0`；重入时传入目标 seed 也会按当前 generation 重签 authority。传入目标 seed 会按新 generation 重签 authority。`open_production_nginx` 在同一组锁内串行完成最终检查与 starter，只接受持久的 `cutover_committed`，不接受中间态 `COMMITTED`。`seal_source_migrated_out` 在锁内验证源端而不重写，较新的源端事务不会被覆盖。

**本卡不开放切主 CLI。** 唯一解锁点是 `DL-154`。在此之前，`authorize-cutover` 与带归档的 `export`/`import --intent=cutover` 仍答 `MIGRATE_CUTOVER_NOT_YET_ENABLED`。生产 outbox 与新主日常写也维持禁闭直到 `DL-154`。

#### 项目专有 `:current` 镜钉与三个切主 CLI（DL-154）

**镜钉使用真实 Docker `run()` 契约，绝不改共享 `:latest`。** `pin_project_current()` 在首次调用前校验全部服务名，并要求整批镜像 ID 为 `sha256:` 加 64 位小写十六进制，然后以独立 argv 条目调用 `docker.run("tag", image_id, "mega2-active/<project>/<service>:current")`。非法输入因此产生零 Docker 调用。CLI 权限失败答 `PIN_PERMISSION_DENIED`，其他非零 tag 结果答 `ACTIVE_TAG_FAILED`。批中 Docker 失败会在持久提交之前中止；无关的既有 `:latest` 条目不会被误判为本操作的修改。

**生产 outbox 持久、只启动一次且幂等。** `start_production_outbox()` 取得双锁，只在持久的 `COMMITTED` 或 `cutover_committed` 状态启动。它在调用 starter 之前先持久化 `outbox_intent` 标记，并在完成后以 `outbox_active` 清除，因此最终同步前的中断不会启动第二个 worker，重试会收敛并报告 `idempotent`。待同步状态答 `OUTBOX_BEFORE_COMMITTED`。无 active grant 的 `cutover_committed` 仍允许普通 `deploy`、`start`、`rebuild`、`backup`、`restore` 与 `update`；恢复路径仍先校验清单的 authority root 与项目。

**三个指定 CLI 以真实生产依赖开放。** `export --intent=cutover <bundle>` 经现有 passphrase-file/fd 通道，用 `stream_decrypt_with_payload_mac` 认证归档。`authorize-cutover <receipt>` 与 `--grant-receipt <receipt>` 同时接受十字段授权与生产回执封装，验签后持有目标双锁，重新检查权限，并要求冻结的本地源端在 deployment、generation、快照与签发密钥上与回执一致，然后才提交 `active_grant`；`--dry-run` 以 `DRY_RUN_UNSUPPORTED` 拒行，绝不写入。`import --intent=cutover <bundle>` 解析部署清单，验证授权（仅在已提交态豁免 TTL）与归档，要求不可变服务镜像 ID 与真实 outbox starter，先打镜钉，再重放持久提交、outbox 及可选 nginx/源端步骤；未提交的目标以 `CUTOVER_COMMIT_REQUIRED` 拒行。缺失输入分别应答 `CUTOVER_BUNDLE_REQUIRED`（导出/导入，含裸 export）或 `CUTOVER_GRANT_REQUIRED`（授权），任何命令输出都不出现 `MIGRATE_CUTOVER_NOT_YET_ENABLED`。独立的 `migrate cutover` 不属于三个入口，保持未接线。
