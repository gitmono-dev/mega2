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

**升级现有 Redis 卷前请停写。** 若旧实例只保存 RDB 快照，先按[转换步骤](#redis-aof)在线启用 AOF，再运行安装器或用新模板重建服务。直接更换启动参数可能读到空库。

### 安装向导与局域网 HTTPS

在本仓执行 `./deploy-local.sh ./macos-orbstack-megaui-compose.yml`。Linux 使用 `./linux-megaui-compose.yml`，纯存储使用同平台的 `*-storage-only-compose.yml`。无参数启动可以交互选择并下载对应配置。启动时可选择简体中文或 English。设置 `MEGA2_DEPLOY_LANG=zh` 或 `en` 可跳过语言菜单。方向键或数字可选择，回车确认，菜单中按 `q` 退出。输入有误时会在原位提示并重新输入。安装阶段逐项显示进度，完整输出写入 `~/.mega2/logs/deploy-local-<时间>.log`（设置 `MEGA2_DEPLOY_DIR` 时位于该目录的 `logs/` 下），失败时显示日志末尾。终端不足 60 列、`TERM=dumb` 或非交互终端时改为逐行输出；设置 `NO_COLOR` 可关闭颜色。

1. **部署内容**。选择包含 MegaUI Web 工作区，或仅部署 Mega2 存储服务。传入 Compose 文件或模式会预选对应部署。向导依次展示并要求确认镜像与拉取策略、应用设置和数据卷；每项都可以修改或返回部署设置。数据卷可使用默认 Docker 命名卷，也可设置宿主机根目录或分别设置四个服务目录；更换目录不会自动迁移已有数据。已有卷默认保留，清空必须输入 `wipe`，且不会清除宿主机绑定目录中的文件。接着选择是否启用 Mega2 的 OCI Registry（容器镜像仓库）。默认沿用当前配置，官方配置默认启用。启用后使用 Git/API 端口的 `/v2/`。选择「启用并修改单层上限」可设置可推送的最大镜像层（默认 1G，对应 `[oci].max_upload_chunk_bytes`；也可用环境变量 `MEGA2_OCI_MAX_LAYER_SIZE` 预设，如 `4G`）。该上限内的请求体会缓存在内存中，请按可用内存设置。随后可独立选择 Artifact 存储，默认启用。关闭后保留已有制品，停止提供仓库制品 API。
2. **访问方式**。默认仅此设备。选择其他设备后，向导读取所选 Compose 中 `x-mega-gateway` 的 Nginx 镜像和 HTTPS 端口，并提示绑定网卡与可选域名。
3. **确认安装**。核对项目、数据卷及访问地址，可查看明细或返回前两步修改。只有明确确认才应用设置。已有容器的重建和数据清空在确认页默认选中退出。

选择“其他设备”后，选定一张主机 IPv4 网卡。新部署默认使用私有域名 `workspace.mega2.internal`，也可输入其他域名或输入 `-` 使用 IP；重新部署时沿用上次选择。**安装程序不会自动配置域名解析**：需要在每台客户端的 DNS 或 hosts 中将所选域名解析到这张网卡的 IP。默认 HTTPS 入口是网页 8443、Git/API 9443 和对象 API 10443；纯存储没有网页入口。可以修改端口。协作使用网页同源的 `/collab`。只有 Nginx 监听选定网卡。对象代理保留签名用的 Host 与路径，并沿用存储权限。

向导在最后确认后才生成私有 CA 和带 IP / 可选 DNS SAN 的 397 天服务器证书。客户端需要通过可信渠道取得并信任输出的 `ca/ca.crt`。CA 私钥保存在本机；Nginx 只挂载服务器证书和对应的私钥。重新运行安装器会沿用该项目 CA 并签发新的服务器证书。证书到期前重新运行即可续签。此流程无需公共 ACME 服务或公网 DNS。配置默认位于 `~/.mega2/secrets/<Compose 项目名>/`，备份时请保护其中私钥和令牌。

共享的 storage-only 栈使用持久化的 `push-token` 文件鉴权。MegaUI 使用 review、网站会话及文档 ACL；已登录工作区用户的文档默认权限仍依照 MegaUI 的现有策略，明确指定的只读角色保持只读。网页和协作镜像需要支持 `MEGA_COLLAB_BROWSER_URL` 和 `MEGA_COLLAB_AUTHZ_URL`。脚本验证内网健康和镜像能力后才启动 Nginx。切回“仅此设备”并确认重建后，安装器关闭本项目的旧入口，可选择保留卷。

本地联调可以先从同一份 MegaUI 源码构建网页、协作和数据库初始化镜像，标记为同一个非 latest 标签。使用 `MEGA2_DEPLOY_PULL_POLICY=missing ./deploy-local.sh ./macos-orbstack-megaui-compose.yml`，在第一步选择「调整镜像」并填入该标签。默认策略为 `always`。

在仓库根目录执行 `./deploy-local.sh --self-test-gateway` 可以离线验证两种系统和两种部署模式的 Compose、证书和端口配置。此检查需要 Docker Compose CLI、Python 3 和 OpenSSL。真实启动还需要可用的 Docker 引擎。

安装器可以识别旧模板的服务清单，但安装和升级要求模板同时提供 `mega2-data-migrate` 和 `mega2-snowflake-cutover`。缺少任一任务时，向导会在移除原网关前停止。请先更新模板。向导会为确认全新的数据库显式运行割接任务。只有 `mega2-snowflake-cutover` 属于 `upgrade` 配置组。普通的 `docker compose up` 不会自动割接。它会先运行 `mega2-data-migrate`，成功后才启动 `mega2`。

自定义 mega2 镜像和数据目录时，应用与迁移任务共用镜像及 `/var/lib/mega2` 挂载。Linux 主机网络下，修改 PostgreSQL、Redis 或 Web 端口会同步更新相应的应用、初始化、割接和协作鉴权地址，并保留 URL 路径。OrbStack 桥接网络内仍使用服务名和容器端口，例如 `megaui-next:7001`，宿主机端口仅用于外部访问。

#### 网关私有文件与保留数据重装

仅使用包含卷迁移和割接任务的模板。安装前备份项目配置、凭据和持久数据。Linux 首次指定新的专用 Mega2 或 RustFS 数据目录时，向导只调整已核实为空的新目录本身。已有目录须允许 UID 10001 写入。遇到拒绝时先检查每一级路径、属主和 ACL，移除路径中的符号链接，按需为 10001 授予目录访问权限。迁移旧版专用绑定目录时，先按第 3 节核对路径和密钥，仅迁移 root 所有的条目。不要递归修改共享父目录或无关文件。

对外共享时，保留安装用户所有的 `0400` 或 `0600` 源文件。断网初始化容器将镜像基础配置、所需的网关配置和凭据分别交付到本次专用卷。目录为 `0500`，文件为 `0400`，属主为 `10001:10001`。向导以该身份验证可读性后，应用和割接任务只读挂载 `/etc/mega2` 和 `/run/secrets`。纯存储的 `push-token` 不通过明文环境变量传给应用。轮换时先停写，备份原文件，用新的 64 位小写十六进制令牌原子替换源文件并保持 `0600`，再重新运行向导。核对 `/readyz`、HTTPS 和旧数据。回滚时停止应用，恢复已验证的旧文件和匹配的快照后重新安装。每次交付使用新卷，旧卷解除引用后由向导按项目归属清理。

保留卷重装、凭据轮换和重建应用不会替换 Redis。保留 `~/.mega2/secrets/<项目名>/snowflake.json`（自定义部署目录时替换 `~/.mega2`）。若向导已关闭原 HTTPS 入口后中止，入口将保持关闭，修正问题并重新安装成功后再验证访问。保留向导生成的覆盖文件，其中包含 PostgreSQL 首装的 120 秒启动宽限期。向导在停写前后核对身份。若回执缺失、PostgreSQL 或 Redis 容器被替换、Redis 重启导致 `run_id` 变化、挂载变化或持久化参数不符，向导将停写并拒绝启动。停止全部写入者，按 [Redis AOF](#redis-aof) 验证备份并完成持久化迁移，确保同一项目的 PostgreSQL、Redis 已就绪。再按 [Snowflake 发号进程](#snowflake-发号进程) 审计并等待时钟越过上界。只有已证明为全新的库才能由向导自动确认。

需要显式恢复时，**仅为本次安装进程**设置 `MEGA2_DEPLOY_RECOVER_THROUGH_MS="$THROUGH_MS"`。向导将这个值传给 `--recover-snowflake-through`。同代后续库还须同时设置 `MEGA2_DEPLOY_JOIN_GENERATION="$GENERATION"`，传给 `--join-snowflake-generation`。这会修改发号状态。核对回执和读回结果后，常规重跑不要再次传入恢复参数。

在安装器外手动割接不会更新安装器的回执。如果刚以受审上界恢复且仍未发号，在所有写入和发号进程保持停止、所有槽仍在该上界时，可为本次重装同时传入上述两个变量，沿用相同上界和新代号登记回执。若已发号、回执不明或状态发生变化，请重新停写并审计历史，按恢复流程处理。手动执行时保留原项目名 `-p`、`--project-directory` 以及按原顺序排列的全部 `-f` 文件，包括安装器生成的覆盖文件。

### 2.1 评估栈（本机试用，推荐入口）

Linux 评估栈可以按需接入 [Orion2、ScorpioFS 和 Buck2](orion-compose.md)，从 MegaUI 变更单的「检查」页触发构建。扩展会启用 Cedar 强制鉴权。是否要求 CI 通过才能合并，需另外选择。

评估栈按平台提供两个变体；两者都从 **Docker Hub 拉取正式发布镜像** `genedna/mega2:latest`（`pull_policy: always`），不构建源码。组件：mega2 + Postgres + Redis + RustFS + `rustfs-init`（自动建 `mega2` 桶）；mega2 在服务启动时自动初始化空 Monorepo，**不需要** `service init` bootstrap。

- [`macos-orbstack-storage-only-compose.yml`](../macos-orbstack-storage-only-compose.yml)——macOS + OrbStack。容器通过 Compose 服务名 `http://rustfs:9000` 访问 RustFS。宿主机下载使用的预签名 URL 保留 `http://mega2-rustfs.orb.local:9000`，请确认宿主机能解析该名称。
- [`linux-storage-only-compose.yml`](../linux-storage-only-compose.yml)——Linux Docker。把 Postgres/Redis/RustFS 发布到宿主机回环，并让 mega2 以 `network_mode: host` 运行，使 `http://127.0.0.1:29000` 对两侧都可达。

预签名 URL 的主机名参与 SigV4 签名。客户端必须能访问签名中的地址，收到链接后请勿替换主机名。OrbStack 上，服务端通过 Compose 网络读写对象，为宿主机客户端生成带 `mega2-rustfs.orb.local` 的签名链接。Linux 上两端使用同一个回环地址。

两个文件都自成一体：只引用镜像与具名卷，没有源码构建或绑定挂载，所以不需要检出本仓库——从 gitmega.ai 下载同名文件，在任意目录即可启动。

以下启动示例仅适用于全新试用环境。已有数据时先按 [Linux](#linux-卷迁移与割接) 或 [OrbStack](#orbstack-卷迁移与割接) 的步骤升级。直接使用模板时，若 PostgreSQL 首次初始化超过健康检查窗口，可先执行 `docker compose -f <文件> up -d postgres`，用 `ps` 和 `logs postgres` 核对初始化进度。等该服务变为 `healthy` 后再启动其余服务。若持续不健康，先排查日志并保留数据卷。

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

直接使用 `linux-megaui-compose.yml` 或 `macos-orbstack-megaui-compose.yml` 时，请选用同一次双仓发布的模板、mega2 和全部三个 MegaUI 镜像。镜像尚未发布齐全时，继续使用上一稳定版本的整套文件和镜像。`website-db-init` 运行 `node --import tsx /app/packages/database/src/migrate-locked.ts`，先通过 `DATABASE_ADMIN_URL` 连接 `postgres` 并在锁内按需建库，再通过 `DATABASE_URL` 连接 `megaui` 并持锁执行迁移。初始化成功后才会启动协作服务。

两个模板都关闭了开发绕过开关。协作服务通过 `MEGA_COLLAB_AUTHZ_URL` 向网站核验文档权限。Linux 使用主机网络，地址为 `http://127.0.0.1:7001/api/internal/collab/access`。OrbStack 通过 Compose 服务名访问 `http://megaui-next:7001/api/internal/collab/access`。

两种环境下，网站在运行时从 `MEGA_COLLAB_BROWSER_URL=ws://127.0.0.1:7002` 读取浏览器连接地址。只有网站和协作服务共享 `MEGA_COLLAB_INTERNAL_TOKEN`。该值也用于签发协作票据。默认值公开，即使只监听回环地址也不能保证票据可信。首次启动前请通过环境变量设置私密随机值，后续每次运行 Compose 时保持一致。轮换时同步重建这两个服务。勿传给浏览器或发布渲染后的配置。

**双仓协同发布：** mega2 与 MegaUI 必须发布同一稳定版本。两个仓库都要存在同名 tag，且最新 `main` CI 均为 `success`；任一仓库缺少同名 tag、CI 运行中或失败时，`.github/workflows/docker.yml` 会阻止镜像发布。同一个 tag（含次版本通道与 `latest`）会发布到 `genedna/mega2`、`genedna/megaui`、`genedna/megaui-db-init` 与 `genedna/megaui-collab`。

**按摘要部署。** 发布工作流保留版本标签的架构检查，并使用 Buildx 创建清单时返回的摘要再次核验 `linux/amd64` 和 `linux/arm64`。检查通过后，`mega2-manifest-digest.txt` 和工作流摘要会给出同一行不可变镜像引用 `<命名空间>/mega2@sha256:<64 位小写十六进制值>`。部署时可直接使用这一行固定镜像。先用 `mega2-manifest-metadata.json` 中的 `repo`、`workflow`、`ref`、`head_sha`、`run_id` 和 `run_attempt` 核对仓库、工作流、版本标签、提交及本次运行和重试序号。

在对应版本标签的 GitHub Actions 运行中，确认本次尝试成功后，下载 `mega2-manifest-digest-attempt-<run_attempt>`。工作流设置的保留期为 90 天。重跑时按本次尝试的序号选择制品，解压后确认上述两个文件都存在。

主分支的 `mono-engine-deploy.yml` 会给 Harbor 部署镜像打上完整的 40 位提交 SHA 标签，方便按提交追踪和回退分支部署。原有 `latest` 和 7 位短 SHA 标签继续保留。工作流摘要给出本次构建的 `仓库@sha256:…`，可据此核对该提交实际部署的镜像。稳定版发布仍须通过两仓的 `release-gate`。

### Linux 卷迁移与割接

以下示例适用于 Linux MegaUI 栈和纯存储栈。请在原栈的启动目录执行。使用独立下载的模板时，进入原下载目录或安装器的项目目录，无需检出仓库。升级前固定 `MEGA2_IMAGE` 的发布摘要，备份数据卷、数据库和 Redis。每条命令都要沿用原栈的项目名 `-p`、`--project-directory`、按原顺序排列的全部 `-f` 文件和环境变量，安装向导生成的覆盖文件也要带上。先用 `--profile upgrade config` 在本机核对卷名与端点，避免把新建的空卷误当作旧数据。不要公开渲染后的密钥。

停止所有写入和发号进程，按 [Redis AOF](#redis-aof) 和 [Snowflake 发号进程](#snowflake-发号进程) 完成持久化检查与历史审计。存量环境须在割接和启动前导出 `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true`。两份模板中的一次性割接服务 `mega2-snowflake-cutover` 和主服务 `mega2` 都必须使用 `network_mode: host`。两服务通过 `*mega2-env` 引用 `x-mega2-env: &mega2-env`，共享 PostgreSQL 与 Redis 端点和 `MEGA_SNOWFLAKE_DOMAIN`。保留原域名标识和逻辑库。

全新零历史库使用割接服务的默认命令。以下是传给镜像入口的参数。实际运行时请使用下方对应模板的 Compose 命令。

```text
service migrate --confirm-snowflake-cutover
```

`mega2` 启动前会等待卷迁移成功。空命名卷可从镜像复制初始文件，已有卷保留原属主。迁移任务以 root 离线执行下列命令，只更改 UID 为 0 的条目。`chown -h` 更改链接本身，保留非 root 目标的属主。请勿在宿主机上直接执行这条命令。绑定挂载和 tmpfs 需单独配置权限。

```sh
find /var/lib/mega2 -uid 0 -exec chown -h 10001:10001 {} +
```

只使用原栈对应的小节。不要同时运行两套模板，它们使用相同的宿主端口。

#### MegaUI

停写后执行卷迁移。

```bash
docker compose -f linux-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-data-migrate
```

确认 PostgreSQL 和 Redis 健康，再从下方三种割接方式中**只选一种**。`THROUGH_MS` 必须来自审计，`GENERATION` 必须来自同代首库的割接回执。

```bash
# 零历史
docker compose -f linux-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

```bash
# 有历史
docker compose -f linux-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

```bash
# 同代加入
docker compose -f linux-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

核对回执中的数据库 ID、代号和 Redis 记录。任一不符就保持停机。核对成功后再启动应用，检查 `/readyz` 和已有对象的读回结果。

#### 纯存储

停写后执行卷迁移。

```bash
docker compose -f linux-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-data-migrate
```

确认 PostgreSQL 和 Redis 健康，再从下方三种割接方式中**只选一种**。`THROUGH_MS` 必须来自审计，`GENERATION` 必须来自同代首库的割接回执。

```bash
# 零历史
docker compose -f linux-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

```bash
# 有历史
docker compose -f linux-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

```bash
# 同代加入
docker compose -f linux-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

核对回执中的数据库 ID、代号和 Redis 记录。任一不符就保持停机。核对成功后再启动应用，检查 `/readyz` 和已有对象的读回结果。

### OrbStack 卷迁移与割接

以下示例适用于 OrbStack MegaUI 栈和纯存储栈。请在原栈的启动目录执行。使用独立下载的模板时，进入原下载目录或安装器的项目目录，无需检出仓库。升级前固定 `MEGA2_IMAGE` 的发布摘要，备份数据卷、数据库和 Redis。每条命令都要沿用原栈的项目名 `-p`、`--project-directory`、按原顺序排列的全部 `-f` 文件和环境变量，安装向导生成的覆盖文件也要带上。先用 `--profile upgrade config` 在本机核对卷名与端点，避免把新建的空卷误当作旧数据。不要公开渲染后的密钥。

停止所有写入和发号进程，按 [Redis AOF](#redis-aof) 和 [Snowflake 发号进程](#snowflake-发号进程) 完成持久化检查与历史审计。存量环境须在割接和启动前导出 `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true`。一次性割接服务 `mega2-snowflake-cutover` 必须与 `postgres` 和 `redis` 共享 Compose 网络。请核对渲染结果，确保割接服务与 `mega2` 的网络集合相同且非空，均通过服务名和容器端口访问依赖。两服务通过 `*mega2-env` 引用 `x-mega2-env: &mega2-env`，共享 PostgreSQL 与 Redis 端点和 `MEGA_SNOWFLAKE_DOMAIN`。保留原域名标识和逻辑库。

全新零历史库使用割接服务的默认命令。以下是传给镜像入口的参数。实际运行时请使用下方对应模板的 Compose 命令。

```text
service migrate --confirm-snowflake-cutover
```

`mega2` 启动前会等待卷迁移成功。空命名卷可从镜像复制初始文件，已有卷保留原属主。迁移任务以 root 离线执行下列命令，只更改 UID 为 0 的条目。`chown -h` 更改链接本身，保留非 root 目标的属主。请勿在宿主机上直接执行这条命令。绑定挂载和 tmpfs 需单独配置权限。

```sh
find /var/lib/mega2 -uid 0 -exec chown -h 10001:10001 {} +
```

只执行原栈对应的小节。两套模板共用容器名 `mega2-rustfs` 和宿主端口 9000，不能同时启动。

#### MegaUI

停写后执行卷迁移。

```bash
docker compose -f macos-orbstack-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-data-migrate
```

确认 PostgreSQL 和 Redis 健康，再从下方三种割接方式中**只选一种**。`THROUGH_MS` 必须来自审计，`GENERATION` 必须来自同代首库的割接回执。

```bash
# 零历史
docker compose -f macos-orbstack-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

```bash
# 有历史
docker compose -f macos-orbstack-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

```bash
# 同代加入
docker compose -f macos-orbstack-megaui-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

核对回执中的数据库 ID、代号和 Redis 记录。任一不符就保持停机。核对成功后再启动应用，检查 `/readyz` 和已有对象的读回结果。

#### 纯存储

停写后执行卷迁移。

```bash
docker compose -f macos-orbstack-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-data-migrate
```

确认 PostgreSQL 和 Redis 健康，再从下方三种割接方式中**只选一种**。`THROUGH_MS` 必须来自审计，`GENERATION` 必须来自同代首库的割接回执。

```bash
# 零历史
docker compose -f macos-orbstack-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

```bash
# 有历史
docker compose -f macos-orbstack-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

```bash
# 同代加入
docker compose -f macos-orbstack-storage-only-compose.yml --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

核对回执中的数据库 ID、代号和 Redis 记录。任一不符就保持停机。核对成功后再启动应用，检查 `/readyz` 和已有对象的读回结果。

### 2.2 源码构建的测试 / 实验栈：`docker/docker-compose-storage-only.yml`

[`docker/docker-compose-storage-only.yml`](../docker/docker-compose-storage-only.yml) 是从源码**构建**镜像的本地 / 实验室参考栈（用于部署演练与 smoke，不是正式分发形态）：mega2 + Postgres + Redis + RustFS，使用 [`config/config-storage-only.toml`](../config/config-storage-only.toml)。与 IT 栈 `docker/docker-compose.test.yml` 可并存（端口不冲突）。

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

**仅限全新空库**。从仓库根目录使用 Bash。先按 [Docker 说明](../docker/README.md) 准备 `0600` 的本机测试令牌。生产环境用 `MEGA2_PUSH_TOKEN_FILE` 指向私有源文件。已有镜像可设置 `MEGA2_IMAGE` 和 `MEGA2_PULL_POLICY=never` 并跳过构建。应用、配置交付和升级任务须固定同一镜像。

```bash
set -e
bridge=(docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml)
"${bridge[@]}" build mega2
"${bridge[@]}" up -d --wait postgres redis rustfs-init
offline() { "${bridge[@]}" --profile upgrade run --rm --no-deps -T "$@"; }
offline mega2-data-migrate
offline mega2-private-init
offline mega2-private-check
offline mega2-snowflake-cutover
"${bridge[@]}" up -d --no-deps --wait mega2
curl -fsS http://127.0.0.1:9000/readyz
```

断网的 `mega2-private-init` 以 root 只读打开宿主令牌和配置，原子投放到分开的专属卷。`mega2-private-check` 先以 `10001:10001` 验证目录 `0500`、文件 `0400` 和可读性。应用和割接任务只读挂载 `/etc/mega2` 与 `/run/secrets`。需要初始化空仓库时，在割接成功后仅执行一次 `"${bridge[@]}" exec -T mega2 mega2 --config /etc/mega2/config.toml service init --yes`。授权路径见 [trunk 指南](./deploy-trunk.md) 第 3 节。

**从旧版升级**。先停止所有写入者，备份并验证 PostgreSQL、Redis、对象和 `mega2-trunk-data`。按 [Redis AOF](#redis-aof) 在线转换旧 RDB，保留原 Redis 卷，检查 AOF 清单、`appendfsync always` 和 `noeviction`。不得直接启动新 Redis 覆盖旧 RDB。使用相同项目和文件集启动依赖，依次运行上面的迁移、交付和读检。迁移只处理 UID 0。按 [Snowflake 发号进程](#snowflake-发号进程) 审计历史并等待所有时钟越界。将上面的空库割接命令替换为 `offline mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"`。同代加入时附加 `--join-snowflake-generation "$GENERATION"`。Redis 重启后也必须停写并显式恢复，核验新回执后才可启动应用并读回旧对象。

**轮换或回滚**。停写后备份并更换源，设置新的 `MEGA2_PRIVATE_REVISION`（项目内唯一），重新交付、读检，再以 `--no-deps --force-recreate` 重建应用。失败时保持停服，恢复旧源、旧版本标识和匹配快照，读检通过后重启。复核令牌和旧数据，仅删除标签属于本项目且无人引用的退役配置卷和秘密卷。不要清理持久数据卷。

使用 `export MEGA2_PRIVATE_REVISION=rev02`（示例）及 `export MEGA2_PUSH_TOKEN_FILE=/absolute/path/to/token`。把版本和源路径保存在受保护的部署环境文件中，每个新 shell 都重新导出，所有 Compose 操作包括 smoke 均使用同一组值。重建前核实当前容器挂载的卷名与预期版本。遗漏版本会回到 `initial`，可能重新启用旧令牌。

### 2.2.1 `push_auth=none` 覆盖变体

仅限隔离本机。匿名写允许匿名上传 LFS，不得对外开放。覆盖文件只切换初始化器的配置来源。沿用上面的 Bash 函数，所有命令成功后再继续。

```bash
bridge=(docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml)
"${bridge[@]}" stop mega2
bridge+=(-f docker/docker-compose-storage-only.auth-none.yml)
offline mega2-private-init
offline mega2-private-check
"${bridge[@]}" up -d --no-deps --wait --force-recreate mega2
```

恢复时去掉第二个 `-f`，再次停服、交付、读检并重建。使用 `docker/docker-compose-storage-only.views.yml` 时先准备隔离库 `mega2_hp25_views`，迁移、割接和应用均用同一覆盖文件、Redis 库 1 和同一 `MEGA_SNOWFLAKE_DOMAIN`。

**保留旧 views 数据**。旧容器内的 `/tmp/mega2-hp25-views` 包含该库的 Vault 密钥。必须在删除或重建容器前停止写入并保存。确认旧容器、数据库及 `mega2-trunk-data` 卷都归属同一项目。用上面的 Bash 函数和基础 `bridge` 数组，移除 auth-none 覆盖后执行。将 `BACKUP_DIR` 指向已创建的私有备份目录。目标目录已存在、密钥缺失或备份不完整时停止，禁止覆盖。

```bash
set -e
umask 077
bridge=(docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml -f docker/docker-compose-storage-only.views.yml)
"${bridge[@]}" stop mega2
old=$("${bridge[@]}" ps -aq mega2)
test -n "$old"
backup=$(mktemp "${BACKUP_DIR:?}/views.XXXXXXXX")
docker cp "$old:/tmp/mega2-hp25-views/." - >"$backup"
tar -tf "$backup" | grep -Eq '^(\./)?vault/core_key\.json$'
"${bridge[@]}" --profile upgrade run --rm -T --no-deps --entrypoint /bin/sh mega2-data-migrate -ec '
  mkdir -m 700 /var/lib/mega2/hp25-views
  tar -xf - -C /var/lib/mega2/hp25-views
  test -s /var/lib/mega2/hp25-views/vault/core_key.json
' <"$backup"
```

备份含密钥，限制访问。完成上述导入后再运行 `mega2-data-migrate`，执行私有文件交付、读检和历史恢复。核对原对象后再退役旧环境。

### 2.2.2 对象存储切换

默认使用 RustFS。使用本地文件后端时，为本节所有 Compose 命令追加参数 `--env-file config/compose.env.storage-only.local`，RustFS 仍会启动。


env 文件内容见 [`config/compose.env.storage-only.local`](../config/compose.env.storage-only.local)；后端契约见 [`refactoring/orbit.md`](./refactoring/orbit.md)。

### 2.3 集成测试栈的旧卷迁移

[`docker/docker-compose.test.yml`](../docker/docker-compose.test.yml) 只在 `app` profile 中启用 `mega2-data-migrate`。启动基础依赖不会迁移数据。升级旧栈时先停止写入并备份 `mega2-data`。应用会等待一次性任务成功。该任务复用测试栈 Redis 镜像的 BusyBox，在无网络的容器中以 root 运行 `find -user 0` 和 `chown -h`，把 UID 为 0 的条目交给 `10001:10001`。它不跟随符号链接，不启动 Redis，也不挂载 Redis 数据卷。

测试栈默认使用本地镜像。`app` 中的 `mega2` 使用 `MEGA2_IMAGE`（默认 `mega2:local`），`web` 中的 `website-db-init` 使用 `MEGAUI_DB_INIT_IMAGE`（默认 `megaui-db-init:local`）。`MEGA2_PULL_POLICY` 和 `MEGAUI_PULL_POLICY` 均默认为 `never`。验证预构建候选镜像时，指定已核验的本地镜像 ID，保持两项策略为 `never`，启动时加 `--no-build`。从源码构建时先取消候选镜像覆盖，使用本地标签。

`web` 中的 `megaui-next` 使用 `MEGAUI_IMAGE`（默认 `megaui-next:local`），和 `website-db-init` 共用 `MEGAUI_PULL_POLICY`。网站启动前须确认本项目的数据库初始化成功。浏览器的协作地址由网站在运行时读取 `MEGA_COLLAB_BROWSER_URL`，测试栈设为 `ws://127.0.0.1:17002`。若更改协作服务对外端口，在覆盖文件中同步更新此值并重建网站容器，无需重建镜像。网站内部访问仍使用 `http://megaui-collab:7002`。

请使用支持运行时协作地址的配套 Web 镜像。旧镜像可能无法启用实时协作。运行 [Web 重载脚本](../scripts/reload-megaui-next.sh) 前也要清除候选镜像和拉取策略覆盖，以免构建时误用候选标签。

`megaui-collab` 使用 `MEGAUI_COLLAB_IMAGE`（默认 `megaui-collab:local`），与另两个 MegaUI 服务共用 `MEGAUI_PULL_POLICY`，默认 `pull_policy: never`。测试栈已移除 `MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED`。协作服务用 `MEGA_COLLAB_AUTHZ_URL=http://megaui-next:7001/api/internal/collab/access` 向网站核验权限。两个服务的 `MEGA_COLLAB_INTERNAL_TOKEN` 必须一致。测试值公开，仅限隔离、可丢弃的测试数据。请勿在共享部署中复用或将其写入日志。

`website-db-init` 从 `/app` 运行 `node --import tsx /app/packages/database/src/migrate-locked.ts`。它通过 `DATABASE_ADMIN_URL` 连接维护库 `postgres` 并在锁内按需建库，再通过 `DATABASE_URL` 连接独立的 `megaui` 库并持锁迁移。请使用包含该脚本的配套 MegaUI 镜像。

MegaUI 的 `scripts/e2e-live-stack.sh` 仍只构建 `mega2`、`website-db-init`、`megaui-collab` 和 `megaui-next`。迁移任务无需预先准备本地应用镜像标签。执行 `bash tests/k8s_test_volume.sh` 可用独立的临时卷核对两轮迁移。

测试栈未为 Redis 配置持久卷。保留旧库时，Redis 重启后按 [Snowflake 发号进程](#snowflake-发号进程) 停写、审计并受控恢复。只有已确认归属且数据全部可丢弃的隔离测试项目，才可对该项目执行 `down -v` 后重建。

**共存实测。** 先确认专用对照项目的 PostgreSQL 和 Redis 在线。为每轮新建独立的 `override.yml`，在下文示例的基础上把 Web 和协作服务的端口也分别用 `!override` 替换为 `127.0.0.1::7001` 和 `127.0.0.1::7002`。启动前检查项目名、容器、网络和卷无冲突。核对预构建镜像 ID，确认本项目的初始化容器退出码为 0 后再启动网站。用同一项目和覆盖文件执行 Compose 的 `port` 命令查询实际端口。分别检查 mega2 和协作的 `/readyz`、网站的 `/api/livez` 返回 200。本例仅适用于直接使用查到的地址的测试客户端。

请勿用浏览器直接登录这个动态端口栈，页面默认的协作地址可能指向其他栈。若要测试浏览器流程，先为该项目分配独占的回环端口，在覆盖文件中同步设置 `MEGA_COLLAB_BROWSER_URL`、`APP_BASE_URL`、`BETTER_AUTH_URL` 和 `BETTER_AUTH_TRUSTED_ORIGINS`，核对端口和来源后再启动网站。

四服务镜像联调还需单独验证房间拒绝行为。网站鉴权接口在缺少内部凭据时应返回 401，携带有效内部凭据但用户无文档权限时应返回 200 且 `allow=false`。未获授权的 WebSocket 连接应认证失败且未同步。每轮结束按创建记录和归属标签核对并删除该轮资源，确认无残留。

**并行测试应用栈。** 在仓库根目录用支持 `!override` 的 Docker Compose 验证下面的覆盖文件。该示例只渲染 `app` 及其基础服务，退出时删除临时文件。每个栈须使用独立项目名和对应的默认网络名。用 `!override` 清除 PostgreSQL、Redis 和 RustFS 的宿主机端口，再将 mega2 的容器端口 8000 映射到回环地址上的动态端口。每个项目使用自己的 Redis 实例，`/0` 指定逻辑库，单靠库号无法隔离两个项目。启用其他 profile 前请另行处理其端口和挂载。

```bash
(
  set -eu
  WORKDIR="$(mktemp -d)"
  trap 'rm -f "$WORKDIR/override.yml"; rmdir "$WORKDIR"' EXIT
  PROJ="it-$(openssl rand -hex 16)"
  cat > "$WORKDIR/override.yml" <<YAML
services:
  postgres:
    ports: !override []
  redis:
    ports: !override []
  rustfs:
    ports: !override []
  mega2:
    ports: !override ["127.0.0.1::8000"]
    environment:
      MEGA_REDIS__URL: redis://redis:6379/0
networks:
  default:
    name: "${PROJ}-net"
YAML
  COMPOSE_PROFILES= docker compose -p "$PROJ" -f docker/docker-compose.test.yml \
    -f "$WORKDIR/override.yml" --profile app config --quiet
)
```

## 3. 二进制 / 容器部署

不想从源码构建时，可以直接用 Docker Hub 上的正式发布镜像 `genedna/mega2:latest`（评估栈 compose 文件拉取的就是它）。自行构建二进制：

```bash
cargo build --release -p mega2   # 产物 target/release/mega2
```

[Dockerfile](../Dockerfile) 使用 `rust:1.97-bookworm` 构建，在 `debian:bookworm-slim` 中以 `mega2:mega2`（UID/GID `10001:10001`）运行。`MEGA2_CARGO_FEATURES` 构建参数默认为空。镜像声明端口 8000 和 2222，保留 `curl`。入口为 `/usr/local/bin/mega2`，默认命令 `service http --host 0.0.0.0 -p 8000` 只启动 HTTP。

镜像预建 `/etc/mega2`、`MEGA_BASE_DIR=/var/lib/mega2` 和 `MEGA_CACHE_DIR=/var/lib/mega2/cache`。挂载卷会遮盖镜像中的目录。只读根文件系统需为 `/tmp` 和数据目录提供可写挂载，并确保 UID 10001 可创建缓存。旧 root 卷先停写、备份，再按 [Linux](#linux-卷迁移与割接) 或 [OrbStack](#orbstack-卷迁移与割接) 的卷迁移步骤核验属主。未完成迁移前不要启动新镜像。

启动 HTTP、SSH 或组合服务时，Linux 和 macOS 会先检查当前进程能否在配置的 `base_dir`（可用 `MEGA_BASE_DIR` 覆盖）内写入和遍历。只有 `EACCES` 或 `EPERM` 会触发权限提示。属主为 root 且组可写的目录（例如 `0:10001`、模式 `2775`）也可以通过。目录尚不存在时仍走正常的初始化流程。

如果官方镜像挂载的宿主机目录被拒绝，先停止所有写入并备份。使用安装器时，先核对 `/var/lib/mega2` 的实际挂载源。设置 `MEGA2_DATA_DIR` 时，专用目录为 `$MEGA2_DATA_DIR/mega2`。单独指定的 `MEGA2_MEGA2_DATA_DIR` 优先。记录密钥摘要与权限。对于全部归 root 所有的专用目录，在宿主机执行 `chown -R 10001:10001 <host-data-dir>`。混合属主目录使用 `find <host-data-dir> -user 0 -exec chown -h 10001:10001 {} +`，用核实过的绝对路径替换占位符。不要对共享父目录、Secret 挂载或无关卷递归改属主。核对密钥内容和私有权限未变后重启并检查 `/readyz`。

宿主目录修复前，请核对上面的 `/var/lib/mega2` 挂载源。若关闭 `log.print_std` 且缓存目录也不可写，文件日志初始化可能早于权限预检失败，导致看不到属主修复提示。排查时可临时设置 `MEGA_LOG__PRINT_STD=true`。

按[配置加载顺序](configuration.zh.md)选择只读挂载的配置文件并保留默认命令。通过 `/api/openapi.json` 核验实际加载的推送策略。`.paths["/api/v1/cl/list"]` 在 trunk 下为 `null`，在 review 下为非空对象。健康探针无法区分这两种配置。

按需要选择 service 形态（CLI 全貌见 `src/commands/mod.rs` 与 [`AGENTS.md`](../AGENTS.md)）：

- `service http --host 0.0.0.0 -p 8000` — 仅 HTTP（Dockerfile 默认）。
- `service ssh` — 仅 SSH（upload-pack）。
- `service multi http ssh -p 8000 --ssh-port 2222` — 单进程同时起 HTTP + SSH（compose 栈用法）。

进程管理：mega2 是单一长驻进程，用 systemd 或容器 restart policy 管理即可；状态全部在外部依赖（Postgres / Redis / 对象存储）与 `MEGA_BASE_DIR` 数据目录。配置热重载为 5s 轮询 watcher，只有白名单字段即时生效，其余字段报 `restart_required`（见 [`src/config/reload.rs`](../src/config/reload.rs)）——改配置后留意日志，需要时重启进程。

在 Unix 上，将 `SIGTERM` 或 `SIGINT` 直接发给 mega2 服务进程。若服务正在初始化数据库或 Vault，或在监听前等待 HTTP 队列锁或 SSH 主机密钥，信号会取消启动，命令以非零状态退出。这个规则也适用于 `service multi`。开始监听后，HTTP 服务会优雅停机，SSH 服务会停止监听并限时等待任务结束。一次性命令收到 `SIGTERM` 时退出码为 143，收到 `SIGINT` 时为 130。`import-repo` 对 `SIGINT` 先执行中断清理，恢复步骤见[用户指南](user-guide.zh.md)。`SIGHUP` 保留系统默认行为。

### Redis AOF

四份官方评估模板在 `/data` 复用原 Redis 具名卷。每个 Snowflake 分配域使用专用、单写主 Redis，开启逐次刷盘并禁止驱逐。禁止自动切主、运行中导入快照或混用其他写入者。逐次刷盘会增加写入和续租延迟，请监控磁盘空间、写入错误和续租耗时。

**将仅有 RDB 的旧卷转换为 AOF。** 以下命令在原 Redis 实例的 `redis-cli` 中执行。全程使用原 Compose 项目、文件、覆盖文件和数据卷。若旧实例已停机，先在隔离环境中用原命令和已核验的备份恢复旧实例。不得在有写入者时切换，也不要执行 `down -v`。

1. 禁用自动重启，停止域内所有签发者和其他写入者，等租约排空。核对旧实例、键数、哨兵值和历史上界。执行 `SAVE`，将 `dump.rdb` 备份到卷外。记录校验和并用 `redis-check-rdb` 校验备份。
2. 在旧实例在线执行 `CONFIG SET appendfsync always maxmemory-policy noeviction`，再执行 `CONFIG SET appendonly yes`。等待 `INFO persistence` 显示本次重写已完成，`aof_enabled=1`，`aof_rewrite_in_progress` 与 `aof_rewrite_scheduled` 均为 0，`aof_last_bgrewrite_status` 与 `aof_last_write_status` 均为 `ok`。核对键数和哨兵。发生错误时保持停写，保留原卷与备份。
3. 保持无写入和无重写，备份整个 `appendonlydir`，包括清单及其引用的全部文件。逐文件核对校验和，在备份上运行 `redis-check-aof appendonlydir/appendonly.aof.manifest`。核验无误后才可停掉原实例，使用新模板仅重建 Redis。临时的 `CONFIG SET` 设置不会替代持久启动参数。
4. 核对 `CONFIG GET appendonly appendfsync maxmemory-policy` 依次对应 `yes`、`always`、`noeviction`，复查哨兵、上界与持久化状态。模板检测到 `dump.rdb` 或 AOF 目录存在而清单缺失或为空时会拒绝启动。清单存在也须核实数据完整性。不要创建空清单或删除旧文件。

Redis 重启会改变 `run_id`。即使高水位完整，旧代也会拒签，普通确认无法恢复。按照下节的历史上界恢复步骤显式换代，逐库完成登记后再启动签发者。另见 [Redis 持久化指南](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/)。

### Snowflake 发号进程

仅在能确认命名空间从未签发过 ID 时才允许自动登记。存量部署、恢复或克隆环境在首次启动前就要为所有使用完整应用上下文的进程设置 `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true`，包括服务副本、`authz bootstrap-admin`、`debug storage-smoke` 和调用这些命令的一次性任务。此开关保留已通过校验的现有绑定。

启用 `database.auto_migrate` 且允许自动登记时，只有在迁移锁内观察到空目录并成功完成首次迁移的完整应用进程可以登记。它会在领取租约前核验 Redis 实例、代号、64 个槽位及租约。新域的预留上界均为零。已有健康域保留原代号和上界，只增加本库绑定。若其他副本在登记完成前被拒绝，待确认同一数据库的标记和代号均已写入后重试。若迁移提交后、登记前中断，重启不会自动补标。请在停止写入并核实历史后执行显式割接。切勿删除迁移记录来触发登记。

每个写库单独准入。停机排空旧写入者，完成迁移和该库的显式割接后，再执行 `service init --yes`。重复初始化和指定 `--commit-time` 也需要准入。单独初始化不会自行写入割接标记。服务和 `import-repo remove` 也必须通过相同检查。

若完整应用最先迁移空库，可以按上述条件自动登记。其他入口只要先执行了实际迁移，就不能再靠服务首启自动登记。包括 `service init`、普通 `service migrate`、`config secret set/rotate/check`、`config validate --resolve-secrets` 和 `config vault reset/rekey/restore`。普通迁移不连接 Redis。

**显式确认。** 停止所有写入者，先确认 Redis 已就绪。对于未绑定库，须从部署外的创建和变更工单核对命名空间、数据库摘要、创建时间、签发历史和责任人，确认从未签发 ID。缺少记录按已有历史处理。空表或新的 Redis 实例都不能证明没有历史。使用与服务相同的配置和已解析的直连 Redis 地址，按顺序执行以下命令。

**使用 Vault 引用时。** 迁移命令不会启动 Vault。先按[配置指南](configuration.zh.md)保存密钥。即使只是写入密钥，也可能已经完成迁移，不能据此签发 ID。显式确认遇到未解析的 `redis.url` 会返回 `snowflake_redis_override_required`。请通过受控密钥注入渠道，只为下方第一条命令设置 `MEGA_REDIS__URL`，使用引用指向的同一 Redis 实例、端口和逻辑库。命令不会读取 Vault 来核对两者，须由运维事先核实。不要把连接值写进命令行、工单或日志。命令结束即移除覆盖，随后用原引用初始化并启动服务。

```bash
mega2 --config /etc/mega2/config.toml service migrate --confirm-snowflake-cutover
mega2 --config /etc/mega2/config.toml service init --yes
```

第一条命令先完成迁移，成功时将 `snowflake_db_id=<摘要> snowflake_generation=<代号>` 写入标准输出。确认退出码为零并核对回执后再运行第二条命令或启动服务。如果关闭连接或输出失败，绑定可能已经写入。保持停写，核实绑定后可重跑确认取回回执。已有完整同代绑定的健康库可重复确认，保留原上界和租约。更换数据库端点后先重新核实身份和历史。

- `snowflake_migration_failed` 表示连接数据库或迁移失败。保持停写，在受控终端运行普通 `service migrate` 排查原因。该命令不访问 Redis 或 Vault，可能应用尚未完成的迁移。修复后重新确认。
- `snowflake_database_close_failed` 表示关闭数据库连接失败。先核验已写入的绑定，再按相同配置重复确认。若使用 Vault 引用，每次确认都要重新注入临时覆盖并在结束后移除。
- `legacy_lease` 表示仍有旧租约。核实旧进程全部停止，等待有到期时间的租约失效。永久键不会自行过期，先核实签发历史并确认无主，再由运维按记录逐键清理。清理租约不能替代历史审计。
- `snowflake_history_bound_required` 表示存在业务数据、查询失败或分配域损坏。先核对数据库权限、锁与域状态。无法证明零历史时保持停写，按已审计的历史上界恢复。Redis 不可用时先修复连接。
- 回滚到旧二进制前先排空新进程，仅对回执中的库执行 `DEL mega2:snowflake:allocator_version:<db_id>`。保留持久上界，禁止清空域。再次升级须重新审计上界。Redis 重启后即使数据卷完整也须显式恢复。

**按历史上界恢复分配域。** 只在需要重建已有签发历史的绑定、Redis 重启、快照恢复或旧版回退后再次升级时执行。命令会更换整个 Redis 分配域的代号，只绑定当前库。共享域仅在第一个库执行这一步。保持全部库停写，再按下文逐库加入。

1. 禁用自动调度，隔离该域所有库的新旧实例，停止后台和一次性任务。核对无租约的旧版固定 worker 和未登记进程均已退出，确认无法再写入，等待全部租约排空。
2. 审计所有已发 ID 的逻辑时间。现行 6+8 位布局用 `1582136402000 + (id >> 14)` 还原 UTC Unix 毫秒。旧版本按其实际布局核对持久化 ID 和外发记录。上界须覆盖所有库、丢失备份区间、逻辑时间超前、停机时钟偏差和全部可读预留。禁止使用当前时间代替审计。无法证明上界时不要恢复。
3. 等应用时钟和 Redis `TIME` 都严格超过上界。将审核后的十进制毫秒值放入 `AUDITED_EPOCH_MS`，按上文直连或临时覆盖规则执行一次。

```bash
mega2 --config /etc/mega2/config.toml service migrate --confirm-snowflake-cutover --recover-snowflake-through "${AUDITED_EPOCH_MS:?}"
```

核对退出码为零、回执中的摘要与 `snowflake_generation` 以及 64 个槽的上界，独占域确认代号已更新即可初始化或恢复服务。共享域还须完成所有库的登记。健康绑定重验只用 `--confirm-snowflake-cutover`，再次传恢复参数会再次换代。不要删除高水位。通用不可用错误也可能来自 Redis 写权限不足或主机时钟早于生成器纪元。若结果不明，保持停写，检查时钟、权限和实际绑定，禁止盲目重跑。

**共享库加入同一代。** 首次建域和停机登记均须按库串行执行。若有其他建域命令先完成，请保持停写，重新核验当前代号、全部绑定和上界。确认每个库都在同一份审计记录中。Redis 的 `recovery_through` 和槽值为相对毫秒，分别加 `1582136402000` 后应等于 `AUDITED_EPOCH_MS`。命令行使用无前导零的十进制 UTC 毫秒。将首库回执里的小写带连字符 UUID 存入 `RECOVERY_GENERATION`，每次切换到下一库的配置，核实同一 Redis 实例和逻辑库。沿用临时覆盖规则。

```bash
mega2 --config /etc/mega2/peer.toml service migrate --confirm-snowflake-cutover \
  --recover-snowflake-through "${AUDITED_EPOCH_MS:?}" \
  --join-snowflake-generation "${RECOVERY_GENERATION:?}"
```

逐库核对退出码为零、数据库摘要正确、回执代号与首库一致。日志中的 `outcome` 分别为 `confirmed`、`recovered`、`joined`。全部成员核验完成前禁止启动任何发号进程。首次成功领取租约即永久关闭本代加入窗口，即使释放也不会重开。

- `snowflake_recovery_app_clock` 和 `snowflake_recovery_redis_clock` 分别表示应用时钟和 Redis 时钟尚未越界或时间异常。核对时间后等待两个时钟严格超过上界。
- `snowflake_recovery_busy` 表示存在 worker 键。复核全域隔离和排空状态。
- `snowflake_recovery_bound` 表示有预留异常或超过上界。复核审计范围和预留记录。
- `snowflake_join_rejected` 表示实例、代号、上界、槽、窗口或租约条件不满足。保持停写并核查。若已领取租约或重启 Redis，须重新排空和审计，再以全域新代号执行完整恢复。不得手动重开窗口。

**Kubernetes 和单机 Compose 割接。** Kubernetes cutover Job、单机 `mega2-snowflake-cutover` 与目标应用 Pod 或服务必须使用完全相同的规范化 PostgreSQL `host:port/dbname`、当前 schema、`MEGA_SNOWFLAKE_DOMAIN` 和 Redis 逻辑库。不要让 Job 直连主库而 Pod 走 PgBouncer 或其他别名。即使访问同一数据库，也会写出不同的 `snowflake_db_id`，Pod 仍会拒绝发号。

先停调度并隔离旧实例，排空域内所有库和 `0..=63` 全部槽，包括未登记写入者。每个 Job 设置指向目标配置文件的 `MEGA_CONFIG`。以下命令按场景选一条，禁止将换代命令放入自动重试流程。

新库已证明零历史，执行普通确认。

```bash
mega2 service migrate --confirm-snowflake-cutover
```

从无 v2 准入的旧版本迁入、回退后重升、Redis 重启、身份改变或历史恢复时，仅对首库执行一次换代。例行更新若仍有健康同代绑定且历史完整，只需普通确认重验。`THROUGH_MS` 等于上文核定的 `AUDITED_EPOCH_MS`。

```bash
mega2 service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

共享域其余用库须先确认已纳入审计。逐一选择各自的配置，传入相同上界，将首库回执的 `snowflake_generation` 填入 `GENERATION`（与上文 `RECOVERY_GENERATION` 相同）。

```bash
mega2 service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

以下命令假定已选中原项目和相同的配置。每条 `docker compose` 命令都要沿用原来的 `--project-directory`、项目名 `-p`、环境变量和按原顺序排列的全部 `-f` 文件，包括安装器覆盖文件。单机先核对 `docker compose --profile upgrade config --services` 列出 `mega2-snowflake-cutover`，数据库与 Redis 必须已就绪。若模板缺少该服务，仅在能复用应用容器的规范数据库端点、Redis 地址和逻辑库、当前 schema 及 `MEGA_SNOWFLAKE_DOMAIN` 的环境中使用二进制流程，否则停止割接。提供该服务的仓库根目录 Compose 模板中，默认命令仅用于已证明零历史的新库。

```bash
docker compose --profile upgrade run --rm --no-deps mega2-snowflake-cutover
```

健康同代且历史完整的例行更新仅需显式重验，使用 `docker compose --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover`。旧版迁入、回退重升、Redis 重启、身份改变或历史恢复时，首库必须覆盖默认命令并带上界。

```bash
docker compose --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

同代后续库逐一切换到该库配置并显式加入。

```bash
docker compose --profile upgrade run --rm --no-deps mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS" --join-snowflake-generation "$GENERATION"
```

**迁移、克隆与回退。** 先按[配置指南](configuration.zh.md)比对身份因素，妥善保存审计依据和脱敏回执，不记录连接地址、凭据或查询参数。以下情况均须核对目标摘要，即使摘要未变，也不能据此推断历史完整。

- `pg_dump` / `pg_restore` 导入新库可能改变数据库 OID。保留原库恢复数据时 OID 可以不变。
- 用 PostgreSQL 15 以前的 `pg_upgrade` 时数据库 OID 可能改变。[PostgreSQL 15 发行说明](https://www.postgresql.org/docs/15/release-15.htm)记录了保留数据库 OID 的变更。升级后仍须比对其他字段。
- 改库名会改变实际库名和连接路径。迁端点时核对主机、端口与路径。即使指向同一数据库，换用规范化后不同的主机别名也会改变 `snowflake_db_id`。
- 物理克隆可保留目录信息。独立集群共用 Redis 和同名端点时，为克隆设置独立、稳定的 `MEGA_SNOWFLAKE_DOMAIN`，防止复用源库绑定。

目标库执行上述隔离排空和历史恢复步骤，其他库同代加入。核对全部回执后，如已退役的库摘要与在用库均不同，可按保存的旧 `snowflake_db_id` 仅执行 `DEL mega2:snowflake:allocator_version:<db_id>`。保留全域持久高水位，再启动新实例。回退旧版本须先排空新进程并撤销回退库的版本标记。重新升级时再次隔离旧进程并审计整个停机及回退期，使用新上界重新恢复。

请将主机、端口与库名直接写在 PostgreSQL URL 的主机部分和路径中。查询参数中的 `host`、`hostaddr`、`port` 或 `dbname` 会改变实际连接目标，Snowflake 准入会拒绝这些写法。省略端口时按 SQLx 使用有效的 `PGPORT`，未设置或无法解析则使用 5432。割接与服务应显式写出相同端口。

成功准入记录一次摘要。拒绝日志中的 `reason=marker_missing` 表示预期键 `mega2:snowflake:allocator_version:<db_id>` 缺失或值不是 `v2`。检查该库的 `mega2:snowflake:generation:<db_id>` 是否与高水位表代号一致，并确认 64 个槽中没有旧版租约。检查失败时不能发号。不要手工补键或删除冲突槽。

共享一个 Redis 逻辑库的进程须独占 worker 租约。未设置 `MEGA_ID_GENERATOR_WORKER_ID` 的副本只认领 `0..=47`，动态进程总数最多 48。计算滚动峰值时，计入旧副本、新副本、临时任务和异常退出后尚未过期的租约。每份租约有效 30 秒，正常每 15 秒续租。异常退出后还要等待预留时间窗结束。

固定编号只能用 `48..=63`，同样必须通过 Redis 独占。与活动 Pod 并行的一次性 Job 请各自分配互不重复且未占用的保留编号，写入该 Job 的 `MEGA_ID_GENERATOR_WORKER_ID`。不要把同一编号写进所有副本共用的环境。非纯数字、越界、编号冲突、动态池已满或 Redis 不可用都会阻止启动。生产环境不使用哈希回退。升级前停写并排空旧进程，特别是旧版本未登记租约的固定编号进程。

分配域由 Redis 主机、端口、逻辑库和固定前缀 `mega2:snowflake:` 确定。所有写入同一业务库的实例必须使用同一分配域。一个进程可连接多个分别获准的 PostgreSQL 库，但只使用一个 worker，不能更换分配域或固定编号。进程线程独立续租，销毁单个应用上下文不会释放租约。

使用专用 Redis 单写主节点，启用 `appendonly yes`、`appendfsync always` 和 `maxmemory-policy noeviction`，持久化数据目录并核验备份。不要在运行时恢复快照或自动切主。分配器通过同一连接读取 `INFO server` 并执行 Lua，要求 `mega2:snowflake:hwm:v2` 保存实例 `run_id`、分配代号和全部 64 个槽的上界。元数据缺失或代号不一致会阻止准入。重启、恢复或换主后必须停写，禁止重调度，排空全域写入者，核实备份和历史签发上界后重新割接。请按[分配域恢复步骤](#snowflake-发号进程)操作。常规应用重建或重新部署必须保留同一 Redis 实例。不要删除高水位或自行补零。

每次认领或续租预留从本机当前时间起 31 秒的逻辑时间，含最多 1 秒预支。进程正常释放时只保留已签发的最高毫秒，未发号则保留上代上界。异常退出或结果不明时保留整个预留窗。即使租约已过期，新进程的时钟也必须越过上界。动态申请会尝试下一个槽，固定编号最多等待 1 秒。预留滚动容量时考虑时钟偏差和剩余预留时间。保持节点时钟同步，检测到回拨后本代停止签发。

一次续租的建连、校验和 Redis 脚本执行共用最多 8 秒。唤醒较晚时，等待时间还受两个原有截止点中较早者限制。只有收到有效确认才能推进截止点。结果不明的写入不得重试。慢续租日志以毫秒记录耗时和预算，失败时另记所处阶段。

进程从每次认领或续租发出前开始计时。单调时钟和系统时钟都必须早于 25 秒截止点，系统时钟不得回拨。续租失败、超时或签发检查失败会永久停止本进程发号，取消服务，并以状态码 1 退出。独立看门狗在 30 秒租约到期前终止未能及时退出的进程。若整个进程或虚拟机暂停，恢复后必须重新检查截止时间。请让编排器重启进程。不要在原进程内重新认领。

正常停服在服务清理结束后关闭整个进程的发号入口，保存原退出码，再停止续租。进程租约收尾总共最多等待 1 秒。时钟越过最后签发的毫秒后，只有令牌和预留上界仍匹配才能释放。释放无法确认时，请按租约和预留窗仍被占用安排重启。

## 4. 外部依赖与最低要求

小内存 Pod 请显式调低 `[pack]` 下的 `pack_decode_mem_size`。默认 `"4G"` 不会自动缩小。也可按[配置指南](configuration.zh.md)使用百分比，在 Linux 上按宿主机与可见 cgroup 各级上限的最小值计算。若上限为 1 GiB，`"25%"` 对应每次解码 256 MiB。为并发推送和其他进程开销预留空间。

| 依赖 | 说明 |
| --- | --- |
| PostgreSQL | 必需。compose 栈用 18.x。traces 搜索所需的扩展初始化、bootstrap 脚本与索引恢复见表后的「PostgreSQL 说明」。 |
| Redis | 必需。compose 栈用 8.x。 |
| 对象存储 | 必需，三选一：本地文件系统（`storage_type="local"`，仅单节点）、S3 兼容（默认，RustFS / MinIO / 云 S3）、GCS。经 [`refactoring/orbit.md`](./refactoring/orbit.md) 的 `build_object_storage` 构建。 |
| Vault | 无外部服务：内嵌 Vault 来自 crates.io `libvault` + [`src/contract/vault/`](../src/contract/vault/)，见 [`refactoring/vault.md`](./refactoring/vault.md)。 |

**Vault 首次初始化**

先用一个副本和独占的可写密钥目录完成首次初始化。Vault 在连接池外单独连接 PostgreSQL，取得会话锁 `(1297043025, 1229867351)` 后检查存储状态。连接和等锁分别受连接池获取时限约束。等锁超时或收到停机信号时不会开始初始化。重置也使用同一把锁，重置会删除数据，不能用作启动重试。

仅当存储和占用记录均为空时，所有者才会持久化随机标识 `core_key.json.owner`，并在数据库中登记。初始化、解封、创建运行令牌并撤销根令牌后，服务以 `0600` 写入同目录临时文件，同步文件，再原子改名为 `core_key.json` 并同步父目录。保留原数据盘和所有者文件，切勿手动删除标记或从空盘接管。已有存储缺少密钥时启动失败，请恢复与数据库匹配的备份。

密钥改名后，Vault 在同一事务中写入提交标记并删除初始化和所有者标记，再移除本地所有者文件。若启动中断，请在原盘上用单个副本重试。保留普通文件 `core_key.json.owner` 的原始内容和 Unix 权限 `0600`，避免卷挂载改变权限。仅当本地标识与库中唯一所有者一致、密钥确实不存在，且清理事务再次确认没有其他占用时，服务才会清空未完成的初始化数据并重试。改名后中断则使用已落盘的密钥解封并补交事务，已提交后遗留的有效所有者文件会在下次成功打开时清除。

每次以可写模式打开 Vault 都会取锁，包括热启动、配置命令和关闭自动迁移的副本。请使用直连或会话级连接池，预留额外连接，并按副本并发启动耗时调整 `database.acquire_timeout`。遇到未完成的初始化或不合规的所有者文件时，先停止其他副本并保全密钥目录和数据库，检查原盘、权限和备份。不要只清空 `vault` 表，相关记录还保存在 `vault_create_once`。仅在明确接受数据丢失并完成备份后，才可通过 `config vault reset --force` 执行计划内重置。存在进行中的初始化、未处理的所有者文件或密钥路径存在但不是普通文件，或目标挂载为只读时，重置会拒绝执行。若已有密钥无法读取，或无法确认挂载状态，重置也会在清库前退出。

如果卷挂载（如设置了 `fsGroup`）改变了残留所有者文件的权限，即使数据库已提交，启动也可能被拒绝。停掉所有副本，备份数据库及原盘，确认是原来的普通文件、只有一个硬链接且内容未变。排除挂载策略反复改写权限后，将该文件权限恢复为 `0600`，用单个副本重试。若初始化中原盘永久丢失，空盘上的 `--force` 也会被拒绝。恢复同一时间点的数据库和密钥目录备份。没有匹配备份时保留现场，切勿手工清表。如确认放弃全部旧数据，请在独立的新数据库和新盘上重新部署。

**为已初始化的副本挂载只读密钥**

首次启动要使用独占的可写目录。为避免 `fsGroup` 改写 `core_key.json.owner` 权限，可预先将专用目录交给 UID/GID 10001，初始化期间不对原盘递归应用组权限。完成提交并安全备份后，将与目标数据库匹配的 `core_key.json` 安全存为同名 Secret 键，切勿放入镜像或提交到仓库。以下 Pod 片段假定 `MEGA_BASE_DIR=/var/lib/mega2`，需合并到实际容器定义中。

```yaml
spec:
  securityContext:
    runAsUser: 10001
    runAsGroup: 10001
    fsGroup: 10001
  containers:
    - name: mega2
      volumeMounts:
        - name: vault-key
          mountPath: /var/lib/mega2/vault
          readOnly: true
  volumes:
    - name: vault-key
      secret:
        secretName: mega2-vault
        defaultMode: 0400
```

示例使用默认路径。若将 Secret 改挂到 `/run/secrets/mega2`，将容器的 `MEGA_VAULT__CORE_KEY_PATH` 设为 `/run/secrets/mega2/core_key.json`，或在 `[vault]` 设置同一 `core_key_path`。环境变量覆盖配置文件，支持 `--key-path` 的维护命令优先使用该参数。更改后重启全部副本。见[配置指南](configuration.zh.md)。

已有密钥的部署可将可写数据目录设为 `0:10001 2775`，将独立的 Secret 以只读方式挂载，密钥文件设为 `0:10001 0440`。服务启动时会解析 `core_key.json → ..data/core_key.json → 时间戳目录/core_key.json`，只读打开目标进行权限预检，不修改密钥，也不按属主拒绝。若出现 `vault core key: permission denied`，核对实际文件的组读权限、进程组及父目录的遍历权限。请修正 Secret 和 Pod 配置，切勿对只读挂载执行递归属主修复。尚无密钥时预检允许继续，首次初始化仍须遵守单一所有者要求。

当 kubelet 应用 `fsGroup` 后，`defaultMode: 0400` 可能生效为 `0440`。确保 UID 10001 可以读取文件。服务沿 `..data` 链接打开真实文件，在同一描述符上检查文件系统的只读标志并读取密钥。挂载目录可以是 `1777`，无需调整。只读文件不得允许组写或其他用户的任何权限。只读密钥必须已具备全部运行令牌且没有根令牌。若需重新签发令牌或更新密钥，停止副本，在受控的可写原盘上完成维护，更新 Secret 后重启副本。可写目录和文件仍分别收紧为 `0700` 和 `0600`。见[错误说明](errors.md)。

**PostgreSQL 说明：**

- **并发启动迁移**。每个启动迁移的副本在连接池外另开一条 PostgreSQL 连接，持有会话级 advisory lock `(1297043025, 1229867350)`，依次完成迁移、写入队列控制行和元数据表族核验或创建。请为每个同时启动的副本预留一条连接，直连数据库或使用会话级连接池。等锁上限为 `database.acquire_timeout` 秒，超时则启动失败，可待其他副本完成后重试。此限制只作用于等锁连接，不限制迁移 SQL 的执行时间。生产环境同库共享锁，单元测试按当前 schema 隔离，测试连接须保留独立的 `search_path`。
- **等锁范围**。默认开启自动迁移。没有待办迁移的常规启动、`service init` 以及复用同一数据库初始化入口的 Vault 配置命令也会取锁。多副本部署可按实际升级耗时调大 `database.acquire_timeout`，同时评估对连接池的影响。持锁后端须支持 `client_connection_check_interval`。
- **分离数据库角色**。在建表前为迁移角色创建的对象设置好运行角色的默认权限，包括 schema 使用、表读写和序列使用。元数据表族会核验权限指纹，建表后直接修改受保护对象的授权可能导致校验失败。先由迁移角色完成初始化或升级，再以无建表权限的运行角色启动，设置 `database.auto_migrate = false` 或 `MEGA_DATABASE__AUTO_MIGRATE=false`。这一路径在只读事务中核对账本、种子和表族，不会自动修复。缺项时先让迁移角色补齐再重启。请勿将整个运行连接设成只读。迁移待办提示也可能表示运行角色看不到迁移账本，请先检查该角色对 `seaql_migrations` 的读取权限。

以下示例仅适用于尚未建表的新库。先创建无建表权限的运行角色 `mega_runtime`。首次迁移前由 schema 所有者执行第一条语句并确认该运行角色没有继承其他建表权限，再由实际建表的迁移角色在目标库执行其余语句。不要将默认权限限制在 `public`，否则会漏掉动态命名的 `mst2q_*` schema。已有库的默认权限不会追溯生效，请先在副本上验证升级方案，避免直接改动受保护表的权限。

```sql
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
ALTER DEFAULT PRIVILEGES GRANT USAGE ON SCHEMAS TO mega_runtime;
ALTER DEFAULT PRIVILEGES GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mega_runtime;
ALTER DEFAULT PRIVILEGES GRANT USAGE, SELECT ON SEQUENCES TO mega_runtime;
```

**升级前的迁移 Job（Pre-Upgrade）**

先备份数据库，使用目标版本镜像和已有配置文件，为一次性 Job 单独注入迁移角色的连接信息。不要把该角色的凭据交给应用副本。运行以下命令。

```bash
mega2 --config /etc/mega2/config.toml service migrate
```

即使配置了 `database.auto_migrate = false`，该命令仍会在上述锁内应用待办迁移、补齐 `queue_control` 单例行并创建或核验根元数据表族。它不初始化 Vault、Redis、HTTP 或 SSH，也不修改配置文件。只有退出码为 `0` 才继续滚动升级。Unix 下收到 SIGTERM 时退出码为 `143`。中断或报错时先暂停升级，核对数据库状态，排除故障后重跑同一命令。

**Trace 搜索扩展**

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

- 在 `trunk` 和 `review` 部署中，将存活探针指向 `GET /healthz`。租约正常时返回 `200 {"status":"alive"}`，不访问 PostgreSQL 或 Redis。
- 将就绪探针指向 `GET /readyz`，建议将 Kubernetes 的 `timeoutSeconds` 设为 `3` 或更长。服务最多用两秒获取连接并检查 PostgreSQL，成功返回 `200 {"status":"ready"}`，失败或超时返回 `503 {"status":"unavailable"}`。数据库故障时可摘除流量，避免仅因数据库不可达而重启容器。
- Snowflake 失租时，仍能响应请求的 `GET /healthz` 和 `GET /readyz` 都返回 `503`。进程可能先于下次探测退出。正常信号停服和仅 PostgreSQL 不可用时，存活探针仍返回 `200`。
- 两条探针都允许匿名访问，不要发送机器人断言头。伪造的断言会返回 `401`。原有 `GET /api/v1/status` 仍返回静态结果，Compose 的 `GET /api/openapi.json` 检查文档端点。
- 就绪检查与业务请求共用数据库连接池。请勿通过公网 Ingress 转发探针。连接池持续饱和可能导致多个副本同时被摘除。可从 `periodSeconds: 2`、`failureThreshold: 2` 开始，按集群实际摘流耗时调整，排障时结合 kubelet 事件、连接池与数据库状态。
- `service http` 和 `service multi` 支持 `--shutdown-readiness-delay-secs`，优先于 `MEGA_SHUTDOWN_READINESS_DELAY_SECS`，默认 `0`，单位为秒。Kubernetes 建议从 `5` 开始。收到停机信号后，服务在这段时间保持监听，`GET /readyz` 立即返回 `503 {"status":"draining"}`，`GET /healthz` 仍返回 `200`。延迟结束后停止接收新连接并排空现有请求。请为连续探测失败和端点变更传播留出时间，并将延迟计入 Pod 的停机宽限期。
- HTTP 停机宽限上限为 `delay + 10 + 30 + 30 + storage_events.shutdown_grace_seconds + 5` 秒。`delay` 为预排空秒数，其后依次计入授权同步、连接排空、并行后台任务收尾、存储事件排空与 5 秒余量。存储事件默认 5 秒，`delay=0` 时合计 80 秒，`delay=5` 时合计 85 秒。`service multi` 使用同一上限等待 HTTP，提前完成即返回。
- 按秒设置 `terminationGracePeriodSeconds >= max(120, 100 + delay, 75 + storage_events.shutdown_grace_seconds + delay + T_multi)`。`T_multi=21`，包括 SSH、配置监听器、投影接收端和强制中止后的收尾各 5 秒，加上进程租约释放 1 秒。`120` 是 `delay=5` 且存储事件宽限为 5 秒时的推荐示例。更改参数后请重新计算，例如延迟 35 秒且存储事件宽限为 10 秒时，至少需要 141 秒。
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
