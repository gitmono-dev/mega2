[English](install-integration-test.md) · 中文

# Mega2 与 MegaUI 安装及集成测试指南

本文档面向参与 `mega2` 与 `megaui` 开发、发布验收和回归验证的开发人员，说明如何使用仓库根目录的 [`deploy-local.sh`](../../deploy-local.sh) 完成本地或局域网 HTTPS 安装，并对 **Mega2 后端引擎**、**MegaUI 浏览器工作区**、**跨层权限与降级边界**以及**安装运维生命周期**开展系统化的集成测试。

> **关于命名与模式说明：**
> - 仓库根目录安装脚本文件名为 `deploy-local.sh`（中划线）。
> - `deploy-local.sh` 支持完整工作区模式（`megaui`，Mega2 以 `review` 模式运行）和纯存储模式（`storage-only`，Mega2 以 `trunk` 模式运行，不含 Web UI）。本文以 `megaui` 全栈作为主测试路径，并单独覆盖 `storage-only` 的核心差异用例。
> - 本文中所有路径、端口、环境变量、命令及接口行为均核对自当前 `mega2` 与 `megaui` 源码；测试数据请务必运行在**一次性/可丢弃的测试实例**上，切勿直接对生产数据执行写测试或 `wipe`。

---

## 1. 测试矩阵与前置条件

### 1.1 测试覆盖矩阵

| 维度 | 覆盖组合 | 说明 |
|---|---|---|
| **平台与网络栈** | `macOS + OrbStack` / `Linux + Docker` | macOS 使用 `*.orb.local` DNS 解析 RustFS；Linux 对 `mega2`、`megaui-next`、`megaui-collab` 使用 `network_mode: host` 并绑定 `127.0.0.1` |
| **部署模式** | `megaui`（完整工作区，8 个服务） / `storage-only`（纯存储，5 个服务） | `megaui` 对应 `push_policy = "review"`；`storage-only` 对应 `trunk` 单分支模式 |
| **访问方式** | 仅本机回环（`127.0.0.1`） / 其他设备局域网 HTTPS（Nginx + 私有 CA） | **关键差异**：默认本机栈为 `MEGA_CEDAR__ENFORCEMENT=off` 与开发协作模式；局域网 HTTPS 栈为 `MEGA_CEDAR__ENFORCEMENT=enforce`、关闭匿名 Git、开启 WebSocket `/collab` 鉴权 |
| **认证模式** | 本地账号认证（`legacy`/`local`，默认） / 飞书企业登录（`enterprise`/`feishu`） | 飞书门禁页（如 `/admin/groups`、`/admin/code-admins`、`/admin/push-queue`、`/admin/notifications`）仅在飞书模式下可用 |

### 1.2 用例优先级定义

- **P0（核心必测）**：每次安装包验证、版本发布或核心链路联调必须全部通过。
- **P1（扩展/可选能力）**：涉及局域网 HTTPS、飞书 SSO、OCI 大层上限、Artifacts、Agent Traces、Libra CLI、自定义数据目录等场景；按本次改动或目标环境覆盖。

### 1.3 开发机前置工具

| 工具 | 用途 | 检查命令 |
|---|---|---|
| Docker + Compose v2 | 容器编排与镜像拉取 | `docker version && docker compose version` |
| OrbStack（仅 macOS） | 提供 `*.orb.local` 域名解析（RustFS 预签名直连） | `docker context ls` / 确认 OrbStack 正在运行 |
| Python 3 & OpenSSL | 向导内部配置渲染、自测与自签 CA/证书生成 | `python3 --version && openssl version` |
| `curl` & `jq` | HTTP API、OpenAPI、healthcheck 测试与 JSON 校验 | `curl --version && jq --version` |
| `git` & `git-lfs` | Smart HTTP / SSH 克隆推送与大文件验证 | `git --version && git lfs version` |
| `ssh` / `ssh-keygen` | Git SSH 与 Traces SSH 测试 | `ssh -V` |
| `libra`（可选） | `libra mega2 browser` 与 Traces interop 测试 | `libra --version` |
| `lsof` / `ss` / `ip` | 向导端口占用检测与 Linux 网卡发现（Linux 需 `iproute2`） | `command -v lsof ss` |

### 1.4 默认端口、地址与凭据速查

| 项目 | 本机回环默认（macOS / Linux） | 局域网 HTTPS 默认（Nginx 网关） | 备注 |
|---|---|---|---|
| **Compose 项目名** | 默认 `mega2`（或显式配置的 `deployment.project_name`；旧版沿用或双栈隔离可能使用 `mega2-megaui-macos` / `mega2-megaui-linux` / `mega2-macos` / `mega2-linux`） | 同左 | 影响状态目录 `$DEPLOY_DIR/secrets/<project>/`（`DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"`） |
| **MegaUI Web** | `http://127.0.0.1:7001/en/signin` | `https://<host>:8443/en/signin` | `megaui-next` 容器 |
| **MegaUI Collab WS** | `ws://127.0.0.1:7002`（健康检查 `http://127.0.0.1:7002/health`） | `wss://<host>:8443/collab`（同源反代） | 网关仅对 `Upgrade: websocket` 放行，否则返回 `426` |
| **Mega2 HTTP / Git / OCI** | `http://127.0.0.1:9000` | `https://<host>:9443` | 含 `/api/v1/*`、`/v2/*`、Git Smart HTTP |
| **Mega2 Git SSH** | `ssh://git@127.0.0.1:2222/project` | `ssh://git@<host>:2222/project`（内部端口自动避让为 `12222` 或 `12223`） | 需在向导中启用 SSH（`megaui` 默认开启，`storage-only` 默认关闭） |
| **RustFS S3 对象端点** | macOS：`http://mega2-rustfs.orb.local:9000`<br>Linux：`http://127.0.0.1:29000` | `https://<host>:10443` | Artifact 预签名 URL Host 参与 SigV4 签名，**严禁改写** |
| **Postgres / Redis** | Linux 绑定 `127.0.0.1:15433` / `16380`；macOS 仅容器内网 | 仅回环/内网（不经网关对外暴露） | Mega2 用 `mega2` 库，MegaUI 用同实例 `megaui` 库 |
| **默认测试账号** | 用户名 `tester` / 邮箱 `tester@mega2.local` | 同左（向导自动生成密码，终端摘要脱敏为 `<redacted>`） | 凭据保存于 `~/.mega2/secrets/<project>/test-account.json` |
| **Cedar 默认初始管理员** | `MEGA_MONOREPO__ADMIN` 默认用户 `mega2`（默认根组为 `admin`） | 同左（向导可修改） | **重要**：MegaUI 以用户的 Better Auth **Name** 映射到 Mega2 主体；仓库 ACL 的 `admins` 字段填写组名（如 `admin`） |

---

## 2. 阶段 0：安装前离线自检

在拉起任何容器前，应在 `/Volumes/Data/mega2` 根目录先运行脚本自带的两项离线检查，确保向导逻辑、四套 Compose 叠加层与 TLS 生成正常。

### `T-PRE-01`（P0）：安装器内置单元测试（`--self-test`）

- **目的**：验证参数解析、环境变量校验、路径规范化、端口冲突检测、覆盖配置生成及测试账号构建等内置逻辑。
- **执行命令**：
  ```bash
  cd /Volumes/Data/mega2
  ./deploy-local.sh --self-test --strict-engine
  ```
- **预期结果**：
  - 进程退出码为 `0`，输出全部自测用例通过，无未预期报错；
  - 在 Docker Compose 主机上，`--strict-engine` 强制实际执行 `compose-override`，引擎不可用时返回非零退出码，输出中不得出现任何匹配 `^skip[ :]` 的行；
  - 无引擎开发机仍可运行普通 `./deploy-local.sh --self-test`，但 CI 与发布验收必须使用 `--strict-engine`；
  - 不会在 `~/.mega2` 写入任何真实部署状态或启动容器。

### `T-PRE-02`（P0）：四套 Compose 网关与 TLS 离线自检（`--self-test-gateway`）

- **目的**：在无需运行 Docker Engine 的情况下，校验 macOS / Linux × `megaui` / `storage-only` 四套栈的 Compose 渲染、端口绑定审计、有无 SSH 下的网关配置、私有 CA 与 397 天服务器证书（IP + DNS SAN）、CA 复用及定点清理逻辑。
- **执行命令**：
  ```bash
  cd /Volumes/Data/mega2
  ./deploy-local.sh --self-test-gateway
  ```
- **预期结果**：
  - 进程退出码为 `0`；
  - 依赖 `docker compose` CLI、`python3` 和 `openssl` 均校验通过，四套网关与 TLS 校验全部绿灯；
  - Linux 的 `repository-gates.yml` 任务会在 Docker 可用后依次运行 `bash -n deploy-local.sh`、本网关检查、`./deploy-local.sh --self-test --strict-engine` 与 `python3 -I -B -m unittest discover -s scripts/tests -p 'test_*.py'`。

---

## 3. 阶段 1：`deploy-local.sh` 安装与配置测试

### 3.1 `deploy-local.sh` 常用调用与环境变量速查

**调用方式：**

```bash
./deploy-local.sh                        # 无参数交互选择模式，按平台下载官方 Compose
./deploy-local.sh megaui                 # 指定 megaui 全栈模式（从 GitHub 下载官方 Compose）
./deploy-local.sh storage-only           # 指定 storage-only 纯存储模式
./deploy-local.sh ./macos-orbstack-megaui-compose.yml   # 直接使用本地 Compose 文件（推荐离线/联调）
./deploy-local.sh https://.../compose.yml               # 从自定义 URL 下载
curl -fsSL https://raw.githubusercontent.com/gitmono-dev/mega2/main/deploy-local.sh | bash  # 管道执行（自动读取 /dev/tty 交互）
```

**支持的环境变量：**

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `MEGA2_DEPLOY_LANG` | 未设置（弹出语言菜单） | 设为 `zh` 或 `en` 跳过语言选择 |
| `MEGA2_COMPOSE_REF` | `main` | 官方 Compose 下载分支或 Tag |
| `MEGA2_COMPOSE_BASE_URL` | `https://raw.githubusercontent.com/gitmono-dev/mega2/<ref>` | 自定义 Compose 下载基地址 |
| `MEGA2_DEPLOY_DIR` | `$HOME/.mega2` | 状态文件、下载的 Compose、密钥、CA 与日志根目录 |
| `MEGA2_DEPLOY_PULL_POLICY` | `always` | 镜像拉取策略：`always` / `missing` / `never` |
| `MEGA2_DATA_DIR` | 未设置（Docker 具名卷） | 宿主机数据卷根目录（自动划分 `rustfs` / `postgres` / `redis` / `mega2`） |
| `MEGA2_RUSTFS_DIR` / `MEGA2_POSTGRES_DIR` / `MEGA2_REDIS_DIR` / `MEGA2_MEGA2_DATA_DIR` | 未设置 | 分别覆盖对应服务宿主机目录（挂载至 `/data`、`/var/lib/postgresql`、`/data`、`/var/lib/mega2`） |
| `MEGA2_TEST_ACCOUNT` | 新装非飞书 MegaUI 为 `true`，其余 `false` | 是否创建默认测试账号并授予 `/project` 写权限 |
| `MEGA2_TEST_USER` / `MEGA2_TEST_EMAIL` | `tester` / `tester@mega2.local` | 默认测试账号用户名与登录邮箱 |
| `MEGA2_TEST_PASSWORD` | 空（自动生成） | 测试账号密码（8–128 位）；保留既有卷时若密码不一致会跳过更新 |
| `MEGA2_TEST_SSH_PUBKEY` | 空 | 公钥文件路径或公钥字符串；写入后自动绑定给测试账号 |
| `MEGA2_SSH_ENABLED` | 新装 MegaUI 为 `true`，storage-only 为 `false` | 是否开启并暴露 Mega2 SSH 服务 |
| `MEGA2_SSH_PORT` | `2222` | 1024–65535（无前导零），若冲突在确认前提示修改 |
| `MEGA2_OCI_MAX_LAYER_SIZE` | `1G` | OCI 单块/分块请求大小上限（1 MiB–64 GiB，如 `512M`、`4G`，对应 `[oci].max_upload_chunk_bytes`） |
| `NO_COLOR` | 空 | 非空则关闭终端彩色输出（窄终端 <60 列或 `TERM=dumb` 自动切换纯文本逐行模式） |

---

### `T-INST-01`（P0）：交互式三步向导标准安装（`megaui` 全栈 + 本机回环）

- **前置条件**：Docker Engine（macOS 为 OrbStack）运行中，本机 `7001`、`7002`、`9000`、`2222`（及 Linux 下 `15433`、`16380`、`29000`）端口空闲。
- **测试步骤**：
  1. 在 `mega2` 根目录按当前平台启动向导（以 macOS 为例，Linux 替换为 `./linux-megaui-compose.yml`）：
     ```bash
     cd /Volumes/Data/mega2
     MEGA2_DEPLOY_LANG=zh ./deploy-local.sh ./macos-orbstack-megaui-compose.yml
     ```
  2. **第 1 步（部署内容）**：
     - 进入主菜单，确认当前已预选 **Mega2 + MegaUI Web 工作区**。
     - 选择 **应用设置**，逐项检查子菜单项是否存在且符合预期：**完成应用设置编辑**、**站点名称**（默认 `Mega`）、**Google 登录**、**GitHub 登录**、**邮件**（支持 `test` 默认 `noreply@mega2-local.test`、`smtp` 默认端口 587、`resend`）、**系统管理员邮箱**（对应 `MEGAUI_SYSTEM_ADMIN_EMAILS`，可回车跳过或输入邮箱）、**AI API**、**测试账号**（确认默认启用并可设置密码/SSH 公钥）、**Git SSH 服务**（确认默认启用，端口 `2222`）。建议在此步输入一个将用于测试 Admin 后台的管理员邮箱（如 `admin@mega2.local`），并保留测试账号与 SSH 开启。
     - 选择 **继续前往 OCI 与制品设置**：保持 **OCI 仓库启用**（单层上限默认 `1G`）与 **构建制品（Artifact）启用**，返回或确认卷设置（默认保留/新建具名卷）。
  3. **第 2 步（访问方式）**：选择 **仅此设备 · 本机回环**。
  4. **第 3 步（核对与确认安装）**：
     - 选择 **查看配置明细**，核对项目名、镜像列表、拉取策略、数据卷、OCI/Artifacts 状态、开放端口及 SSH 配置。
     - 确认应用安装，等待镜像拉取/启动、健康检查与测试账号初始化完成。
- **预期结果**：
  - 安装进度逐项完成并退出码为 `0`；
  - 终端最终摘要打印出 Web 地址（`http://127.0.0.1:7001`）、Mega2 API/Git 地址（`http://127.0.0.1:9000`）、SSH 地址（`ssh://git@127.0.0.1:2222/project`）、以及默认测试账号 `tester` / `tester@mega2.local` 的脱敏摘要（密码与令牌均显示为 `<redacted>`，并给出 `~/.mega2/secrets/<project>/test-account.json` 凭据文件路径）；
  - 同阶段向导已在 Mega2 为 `tester` 授予 `/project` push 权限（通过读取 `/.mega_cedar.json` 并合并一条 CL，仅当配置满足条件且未手动禁用测试账号时执行），并记录完整的 `docker compose` 组合命令。

### `T-INST-02`（P0）：安装后容器健康状态、产物目录与基础就绪核对

- **重要说明**：`deploy-local.sh` 生成的 `$DEPLOY_DIR/secrets/$PROJECT/deploy-local.compose.yml`（其中 `DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"`，`PROJECT` 为安装器实际选定的项目名——全新安装默认为 `mega2`，或安装器摘要与日志命令中打印的配置/隔离项目名）已是自包含的脱敏私有 Compose 文件（包含各服务 `format: raw` 的 `env_file`，启用外部访问时亦已折叠网关配置）。日常 `ps`、`logs`、`stop`、`start`、`config --quiet`、`down` **必须传入 `-p "$PROJECT"`、`--project-directory` 并只传 `-f "$SECRETS/deploy-local.compose.yml"`**（与安装器最后打印的查看日志命令前缀一致）。切勿在其前方叠加或回退使用基础 Compose 模板（`$BASE_COMPOSE`），也不要重复传入 `gateway.json`，否则模板中的显式 `environment:` 默认值会覆盖 `env_file`。始终强制要求 `"$SECRETS/deploy-local.compose.yml"` 存在且项目证据与 `"$PROJECT"` 一致，缺失或不匹配时必须立即停止。
- **测试步骤**：
  1. 解析 `DEPLOY_DIR` 与实际选定的 `PROJECT`，校验 `"$SECRETS/deploy-local.compose.yml"` 与项目证据，组装本次安装对应的 `COMPOSE_ARGS` 并检查容器状态、产物目录与日志：
     ```bash
     DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
     # PROJECT 设为 deploy-local.sh 实际选定/打印的项目名（全新安装默认 mega2）
     PROJECT="${PROJECT:-mega2}"
     BASE_COMPOSE=/Volumes/Data/mega2/macos-orbstack-megaui-compose.yml   # Linux 为 linux-megaui-compose.yml
     SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
     test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
       "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     [ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
       "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
     COMPOSE_ARGS=(--project-directory "$(dirname "$BASE_COMPOSE")" -p "$PROJECT" -f "$SECRETS/deploy-local.compose.yml")

     docker compose "${COMPOSE_ARGS[@]}" config --quiet
     docker compose "${COMPOSE_ARGS[@]}" ps -a
     ls -la "$DEPLOY_DIR"/
     ls -la "$SECRETS"/
     ls -lt "$DEPLOY_DIR/logs/" | head -n 5
     ```
  2. 读取测试账号凭据文件权限与内容结构：
     ```bash
     ls -l "$SECRETS/test-account.json"
     jq '{username, email, project_path, ssh_key_added, has_password: (.password|length>=8), has_token: (.http_token|length>0)}' \
       "$SECRETS/test-account.json"
     ```
  3. 检查 Web、Collab、Mega2 健康端口与数据库初始化状态：
     ```bash
     curl -fsS http://127.0.0.1:7001/api/health | jq .
     curl -fsS http://127.0.0.1:7002/health | jq .
     curl -fsS http://127.0.0.1:9000/api/v1/status && echo ""
     curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9000/api/openapi.json
     ```
- **预期结果**：
  - `postgres`、`redis`、`rustfs`、`rustfs-init`、`mega2`、`megaui-collab`、`megaui-next` 全部处于 `Up (healthy)`；`website-db-init` 为一次性任务且状态 `Exited (0)`。
  - `$SECRETS/test-account.json`（`$DEPLOY_DIR/secrets/$PROJECT/test-account.json`）权限为 `0600`，`has_password: true`、`has_token: true`、`project_path: "/project"`。
  - `$DEPLOY_DIR/logs/deploy-local-*.log` 完整记录安装过程。
  - `:7001/api/health` 返回 `{"status":"healthy", ...}`（HTTP 200）；`:7002/health` 返回 `{"ok":true,"service":"megaui-collab",...}`；`:9000/api/v1/status` 返回 `"http ready"`；`:9000/api/openapi.json` 返回 `200`。

### DL-07 · 凭据验证

核对交互安装（自动生成随机密钥）生成的 `0700` `$DEPLOY_DIR/secrets/$PROJECT/` 目录与 `0600` 分服务 `env_file`，并确认 Redis 和 Nginx 无秘密。含 `$%@` 特殊字符测试口令的验证（DSN 只编码一次、RustFS 保留原值）通过 `scripts/tests/test_secrets_mgr.py`（`test_dl07_encode_once_raw_s3`）执行。确认控制字符和未纳管非空卷（包括模板中的残留绑定目录、解析到 `device/subpath` 的 Compose 长格式本地绑定卷 `volume.subpath`（非法或符号链接子路径以 `UNMANAGED_VOLUME`/`UNSAFE_BIND` 失败关闭）、自定义具名卷以及 `external: true` 外部卷——`docker compose down -v` 不会删除外部卷，因此 `wipe` 会以 `UNMANAGED_VOLUME` 拒绝且 `create` 会将其视为既有数据）均在写入前被拒绝，同时确认 `wipe` 在 `docker compose down -v` 前校验所有既有在线凭据文件（含 `website-db-init.env`）并私有暂存校验完整候选生成、在删卷成功且校验卷无残留后再在安装锁保护下逐文件原子替换发布已校验凭据并退场旧服务文件（出错或收到 `INT`/`TERM` 时先回滚再清理恢复数据；若遭遇断电或 `SIGKILL` 等突发中断，重试前须核对完整凭据代际及保留的恢复备份），在 `ensure_project_secrets` 层面从 `storage-only` 切换到 `megaui` 可安全生成新增 Web 凭据且仍保留绑定卷的 PG/RustFS 防护（交互向导本身仍保持 `STACK_MODE_MISMATCH` 模式隔离防护）。同时验证交互安装摘要将测试账号密码与 HTTP 令牌脱敏为 `<redacted>` 并保留私有凭据文件路径。

```bash
python3 -I -B -m unittest discover -s scripts/tests -p 'test_secrets_mgr.py' -k '*.test_dl07_*'
```

### DL-33 · 凭据验证

保留历史基础 Compose 模板、`deploy-local.compose.yml`、`gateway.json`、`test-account.json` 与随机密钥文件（`rustfs-secret`、`rustfs-access`、`postgres-password`、`admin-token`、`auth-secret`、`collab-token`、`mail-token`、`push-token`）。验证 `secrets_mgr.cli` 的 `--dry-run` 与 `--print-config` 不创建项目目录且保持内容不变，验证顶层 `./deploy-local.sh` 接入路径（`./deploy-local.sh --non-interactive --mode=storage-only --regenerate-secrets` 在空卷重新生成 32 字节凭据并在保留卷返回 `ROTATION_REQUIRED` 拒绝；`./deploy-local.sh --non-interactive --dry-run` 在历史探针失败或凭据冲突时 Fail-Closed 并保证 `secrets/` 零写入，同时不阻断无历史产物的纯净预览），并验证 `--dry-run` 在只读认证探针（非回环 PG 口令认证并拒绝 `trust` 绕过与含未验证 `hostssl`/`hostnossl`/`hostgssenc`/`hostnogssenc` 在内的不确定规则、不修改持久别名的 RustFS 候选密钥鉴权，以及含 `test-account.json` 的 `BEGIN READ ONLY` 零持久写入 PostgreSQL 校验——首次纳管 `megaui` 且存在 `test-account.json` 时要求具备完整 `username`/`email`/`password`/`http_token` 记录，并在只读事务中核对 `password`（`megaui` 库 `user`/`account` scrypt）与 `http_token`（`mega2` 库 `access_token` 未过期有效令牌）均解析为同一个未被封禁的用户（优先取 `name`，否则取邮箱 `@` 前的本地部分），且拒绝多用户共享令牌（`LEGACY_AUTH_UNPROVEN`），同时强制校验已保存 `.env`、内联 Compose、`gateway.json` 与运行时 DSN 必须指向服务各自的目标数据库（`mega2`、`megaui` 或 `postgres`）及预期端口（回环地址使用已发布的 Postgres 端口，`postgres` 主机使用 `5432`），否则以 `CREDENTIAL_CONFLICT` 拒绝）的辅助凭据核对前后目录内容不变。模拟正反顺序的相互矛盾 `--dry-run` / `--set deployment.dry_run=false` 参数、混用 `--regenerate-secrets` 与已持久化键 `--unset`（`CONFLICTING_ARGUMENT`）、未知 `secrets_mgr.main` 子命令或越界参数、重复 YAML 映射键、不安全基础模板 `env_file` 条目（`UNSAFE_CREDENTIAL_FILE` / `UNSUPPORTED_LEGACY_FORMAT`）、Compose `environment` 与已验证网站凭据冲突、首次纳管 `megaui` 时残缺 `test-account.json` 记录（`LEGACY_AUTH_UNPROVEN`）、部分 `.env` 写入中断及未完成代际重试时的 saved-vs-legacy `CREDENTIAL_CONFLICT`、`megaui-next.env` 回滚失败保留未完成标记、暂存与提交之间历史凭据源文件消失、基线歧义以及探测失败，确认在发布前 Fail-Closed 中止（并分别验证：已保存 `deploy-state.json` 中保留的已配置宿主机绑定路径 `paths.postgres_dir`/`paths.rustfs_dir` 在创建 `install.lock` 或项目目录前即执行锁前拒绝；而 `--regenerate-secrets` 在遇到未识别/外部卷或带 `driver_opts` 的 Compose 卷（如 `shared_pg`）时先获取 `install.lock` 再在锁内以 `ROTATION_REQUIRED` 拒绝，且保证凭据与数据卷均未被修改）。`keep` 必须复用完整代际，`--regenerate-secrets` 在非 dry-run 默认项目选择遇到 Docker 清单探测失败时以 `PROBE_FAILED` 失败关闭，在 `megaui` 模式下保留非随机 `WEB_SECRETS`，并在排除此前模式模板默认项（如 `x-mega-gateway` 的 `web` 端口差异以及 `MEGA_MONOREPO__PUSH_POLICY`、`MEGA_CONFIG`、`MEGA_OAUTH__WEBSITE_API_BASE_URL`、`MEGA_GIT__PUSH_AUTH` 等模式专属 `mega2` 环境默认值）的前提下从 `megaui-next.env`、`deploy-local.compose.yml` 与 `gateway.json` 保留用户自定义非秘密服务字段和无关 Compose 覆写，使跨模式 `storage-only` ↔ `megaui` 重新生成在双向均能无泄漏地通过（存在冲突、无法无损保留的覆写或 Compose `extends`、`include` 与 YAML `<<` 合并键时返回 `CREDENTIAL_CONFLICT` / `UNSUPPORTED_LEGACY_FORMAT` 失败关闭），`storage-only` 重新生成时原子清理过时的 MegaUI `.env` 文件以确保后续 `keep` 正常通过，且在 `commit-staged` 与 `finalize-staged` 之间中断并使 `.generation.json` 处于 `publication_pending` 状态时，受管 `keep` 重试可通过 `finalize-staged` 完成恢复（未完成纳管或写前中断仍保持拦截直至校验通过）。

```bash
python3 -I -B -m unittest discover -s scripts/tests -p 'test_*.py' -k '*.test_dl33_*'
```

### DL-84 · 凭据验证

在模拟保留的宿主绑定 `PGDATA`（含 `127.0.0.1` 回环 `trust` 与非回环 `scram-sha-256`、区分传输/容器断连错误与显式口令拒绝、从 `deploy-local.compose.yml` 解析保留的 macOS `postgres:5432` 与自定义端口 Linux 端点及 `--set deployment.platform` / `--set ports.postgres` 显式覆盖校验、在写待决前和恢复时核对运行容器实际 `PGDATA` 与挂载一致，以及缺失本地消费 env 文件时的拒绝）与外置 PG 后端（含无 `postgres.env` 时的显式回环端点、当 `postgres.env` 仍存在时在首次轮换和恢复阶段均拒绝拆分的回环外置目标、验证 `external_pg` 固定显式端口/`:5432` 并清除 `PGPORT` 环境变量，以及 `--secret-file database.external_mega2_url=...`、`--secret-file database.external_admin_url=...`）下，验证首次轮换在写待决或发 `ALTER ROLE` 前先核对连通性、旧口令认证、口令认证拦截与外置管理连接（容器停止报 `PROBE_FAILED`、`trust` 后端报 `ROTATION_LOGIN_FAILED`，均零日志零 `ALTER`），验证缺少选项值（如 `--deploy-dir --dry-run`）的畸形参数在创建目录或调用后端前即拒绝，验证未显式传入业务 `--secret-file` 的新外置轮换以 `ROTATION_TARGET_MISSING` 中止，验证含 `password=`/`passfile=` 查询参数的已保存消费 DSN（`mega2.env`、`megaui-next.env`、`megaui-collab.env`、`website-db-init.env`）在首次轮换变更后端前与恢复阶段均以 `INVALID_PG_ADDRESS` 拒绝且保持既有 `secrets-rotation.pending.json` 原封不动，验证 `secrets-rotation.pending.json` 先于 `ALTER ROLE` 完成父目录 `fsync`（SQL 仅传 SCRAM-SHA-256 校验器而非明文口令），`sync_dir` 失败重试时阻止提前执行 `ALTER`，且本地轮换在写待决前拒绝非本地 DSN 目标。验证 `/var/lib/postgresql` 下的兄弟非 `PGDATA` 绑定（如 `PGDATA=/var/lib/postgresql/18/docker` 时的 `/var/lib/postgresql/conf`）、非空父目录绑定下嵌套具名卷 `PGDATA`（显式 `PGDATA=/var/lib/postgresql/data` 与 `postgres:18.7-alpine3.24` 默认 `/var/lib/postgresql/18/docker` 且 `paths.postgres_dir` 指向父目录）、`paths.data_dir`（`MEGA2_DATA_DIR`）及 `paths.postgres_dir` + `paths.rustfs_dir` 下与保留 `PGDATA` 绑定共存的保留非 `PGDATA` 绑定（在线换密与 `--dry-run` 均仅轮换 PostgreSQL 凭据，而具名卷 PostgreSQL 搭配保留 `paths.rustfs_dir` 仍以 `ROTATION_REQUIRED` 拒绝）、未挂载自定义 `PGDATA=/srv/pg` 且保留 `paths.postgres_dir`（拒绝未知挂载回退）以及带具名卷的混合绑定在离线 `--regenerate-secrets` 时仍以 `ROTATION_REQUIRED` 中止，而无 `paths.postgres_dir` 时的独立 PG18 `/var/lib/postgresql/18/docker` 绑定可进入在线换密路径（容器停止时以 `PROBE_FAILED` 中止，运行中且强制口令认证时成功完成在线换密），缺失 `postgres.env` 但存在已保存回环或外置业务 DSN 且未提供业务 `--secret-file` 时以 `ROTATION_TARGET_MISSING` 拒写并保持原文件不变。模拟提交后中断，在仓库根目录保留原 `MEGA2_DEPLOY_DIR`、`-p`、`--mode` 与外置 `--secret-file` 参数恢复轮换（并验证本地与选择性外置代际在无 `postgres.env` 且与未轮换 `@postgres:5432` 消费者共存时于 WAL 清理后的幂等重跑恢复），确认并发恢复（包括仓库检出省略 `--regenerate-secrets` 的恢复，以及单脚本/管道模式通过 `./deploy-local.sh --non-interactive --regenerate-secrets --set deployment.resume_secrets_rotation=true --set deployment.project_name=... --mode ...` 的恢复）在 `install.lock` 锁保护下先获锁者完成清理后次位恢复者只读无操作正常退出且全过程仅 1 次 `ALTER ROLE`、已提交口令不变、绝无第三套口令，确认恢复探测 `PROBE_FAILED` 结果不明时保留待决文件且管理写调用为零，提交前重试遭遇外部改密时以 `CREDENTIAL_CONFLICT` 中止而不重发 `ALTER`，`adopted` 标记在发布中断与后续 `preflight` 中得以保留，口令校验登录通过后文件原子更新、没有生成第三套口令、向导/`prepare`/悬空符号链接均闭锁拦截（且向导报错提示在仓库根目录执行并包含 `-p`/`--mode`/`MEGA2_DEPLOY_DIR` 且不含 `--regenerate-secrets`）、待决 WAL 遇到内联消费者配置时保留待决文件并在恢复规范受控 `.env` 引用（不调用受阻常规向导）后再续跑恢复、CLI `--dry-run` 与 `--print-config` 均对所有秘密值脱敏（且拒绝 `--dry-run --set deployment.dry_run=false`）并保持零落盘，且待决文件已删除。另见[保留数据时的 PostgreSQL 换密](../deployment.zh.md#保留数据时的-postgresql-换密)。

```bash
# 单元测试套件（在仓库根目录执行）
python3 -I -B -m unittest discover -s scripts/tests -p 'test_secrets_rotation_pending.py' -k '*.test_dl84_*'

# 保留宿主绑定 PGDATA 的崩溃恢复（在仓库根目录执行；复用原 MEGA2_DEPLOY_DIR、-p "$PROJECT"、--mode "$MODE"，恢复时省略 --regenerate-secrets）
MEGA2_DEPLOY_DIR="$DEPLOY_DIR" python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE"

# 外置 PostgreSQL 的崩溃恢复（在仓库根目录执行；复用原 MEGA2_DEPLOY_DIR、-p "$PROJECT"、--mode "$MODE" 与外置 DSN --secret-file 参数）
MEGA2_DEPLOY_DIR="$DEPLOY_DIR" python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p "$PROJECT" --mode "$MODE" \
  --secret-file database.external_mega2_url=/private/external-mega2-dsn \
  --secret-file database.external_admin_url=/private/external-admin-dsn
```

### `T-INST-03`（P1）：本地自建镜像双仓联调安装（`MEGA2_DEPLOY_PULL_POLICY=missing`）

- **目的**：验证在联调未发布的 `mega2` / `megaui` 代码时，使用同批次本地镜像标签不被远程 `latest` 覆盖。
- **测试步骤**：
  1. 从同一份源码构建并打上自定义 Tag（例如 `dev-local`，MegaUI 三个镜像必须使用同一版本标签）：
     ```bash
     # 在 /Volumes/Data/mega2 下
     docker build -t genedna/mega2:dev-local .
     # 在 /Volumes/Data/megaui 下
     docker build -f apps/web/Dockerfile --target runner -t genedna/megaui:dev-local .
     docker build -f apps/web/Dockerfile --target db-init -t genedna/megaui-db-init:dev-local .
     docker build -f apps/collab-server/Dockerfile -t genedna/megaui-collab:dev-local .
     ```
  2. 使用 `MEGA2_DEPLOY_PULL_POLICY=missing`（或 `never`）运行向导：
     ```bash
     cd /Volumes/Data/mega2
     MEGA2_DEPLOY_PULL_POLICY=missing ./deploy-local.sh ./macos-orbstack-megaui-compose.yml
     ```
  3. 在第 1 步选择 **调整镜像**，分别填入上述 `dev-local` 镜像标签并确认安装。
- **预期结果**：
  - 向导不会重新从 Docker Hub 拉取覆盖本地镜像；
  - `secrets/<project>/deploy-local.compose.yml` 中 `pull_policy` 与镜像 Tag 均为 `dev-local`，所有容器基于本地构建镜像启动健康。

### `T-INST-04`（P1）：自定义宿主机数据卷路径与端口冲突处理

- **测试步骤**：
  1. 临时占用 `7001` 或 `9000` 端口（例如 `python3 -m http.server 7001 --bind 127.0.0.1 &`），并设置 `MEGA2_DATA_DIR` 指向临时目录：
     ```bash
     TMP_DATA=$(mktemp -d)
     MEGA2_DATA_DIR="$TMP_DATA" ./deploy-local.sh ./macos-orbstack-megaui-compose.yml
     ```
  2. 在第 1 步检查 **数据卷** 子菜单确认目录映射；完成第 2 步访问方式选择后立即观察端口冲突检测与重分配提示（注：端口检测在进入第 3 步核对页之前、即第 2 步 `access_step` 末尾自动触发）。
- **预期结果**：
  - 数据卷子菜单正确展示 `$TMP_DATA/{rustfs,postgres,redis,mega2}`；若两个服务配置了完全相同的宿主机路径，向导会校验拦截（测试时亦应人为避免父子目录嵌套路径）。
  - 向导检测到端口占用后拒绝直接使用该端口，提示输入空闲新端口；分配新端口后在第 3 步核对并正常完成安装。
  - 注：若改用非 `7002` 的 `collab` 端口，向导会自动配置 `MEGA_COLLAB_BROWSER_URL=ws://127.0.0.1:<new_port>`。
  - 测试后记得释放临时占用的端口与目录。

### `T-INST-05`（P0）：`storage-only` 纯存储模式安装

- **目的**：验证脱离 MegaUI 独立部署 `mega2`（`trunk` 模式）。
- **测试步骤**：
  1. 如当前已有 `megaui` 测试实例，建议先清理或独立验证（macOS `macos-orbstack-storage-only-compose.yml` / Linux `linux-storage-only-compose.yml`）：
     ```bash
     cd /Volumes/Data/mega2
     ./deploy-local.sh ./macos-orbstack-storage-only-compose.yml
     ```
  2. 第 1 步确认进入 **Cedar 写管理员** 与 **Git SSH 服务**（默认关闭，可按需测试开启），OCI 与 Artifact 保持启用；第 2 步分别观察 **仅此设备**（`push_auth=none`）与 **其他设备**（自动生成 `push-token` 文件并强制 `push_auth=token`）。
- **预期结果**：
  - 仅启动 5 个服务：`postgres`、`redis`、`rustfs`、`rustfs-init`、`mega2`（无 `megaui-*` 容器，无 `7001`/`7002` 端口）。
  - `mega2` 配置为 `MEGA_MONOREPO__PUSH_POLICY=trunk`、`MEGA_CEDAR__ENFORCEMENT=off`。
  - 即使第 1 步在 `storage-only` 中开启了 SSH，普通代码 SSH 仍保持 `MEGA_GIT__SSH_RECEIVE_PACK=false`（仅 clone/fetch）。

### `T-INST-06`（P1）：局域网 / 外部设备 HTTPS 安装与私有 CA 信任

- **目的**：验证多设备访问、Nginx TLS 网关、397 天叶子证书、私有 CA、`MEGA_CEDAR__ENFORCEMENT=enforce` 及同源 `/collab` WSS。
- **测试步骤**：
  1. 执行 `./deploy-local.sh ./macos-orbstack-megaui-compose.yml`（或 Linux 对应文件）。
  2. 第 2 步选择 **其他设备 · Nginx HTTPS**：
     - 选定本机一张局域网 IPv4 网卡（如 `192.168.1.50`）；
     - 域名输入 `-`（直接使用 IP）或自定义域名（需确保客户端 `/etc/hosts` 或 DNS 已指向该 IP）；
     - 核对并保留（或按需调整）默认 HTTPS 端口：Web `8443`、Git/API `9443`、Objects `10443`、SSH `2222`（内部 SSH 默认避让为 `12222`，若 `12222` 与外部 SSH 端口冲突则自动取 `12223`）。
  3. 确认安装并等待网关就绪。
  4. 从当前生效的 `deploy-local.compose.yml` 解析实际叶子证书挂载路径并校验 CA 与 SAN：
     ```bash
     DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
     PROJECT="${PROJECT:-mega2}"   # deploy-local.sh 实际选定的项目名
     SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
     test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
       "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     [ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
       "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
     LEAF_CRT=$(jq -r '.. | objects | select(.target? == "/etc/mega-tls") | "\(.source)/server.crt"' "$SECRETS/deploy-local.compose.yml" | head -n 1)
     openssl x509 -in "$SECRETS/ca/ca.crt" -noout -subject -dates
     openssl x509 -in "$LEAF_CRT" -noout -subject -dates -ext subjectAltName
     ```
- **预期结果**：
  - 安装成功并额外拉起标注为本项目网关的 Nginx 容器；`$LEAF_CRT`（位于 `$SECRETS/tls-releases/<id>/server.crt`）有效期约 397 天且 SAN 包含所选 IP 与可选域名。
  - Nginx 容器仅挂载叶子证书与私钥，**未挂载** `ca/key.pem`。
  - 覆盖配置文件中已自动启用：`MEGA_CEDAR__ENFORCEMENT=enforce`、`MEGA_GIT__ANONYMOUS_ACCESS=false`、`MEGA_COLLAB_BROWSER_URL=/collab`、`MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED=0`、`MEGA_COLLAB_AUTHZ_URL=.../api/internal/collab/access`、`S3_PUBLIC_URL=https://<host>:10443/mega2`、`MEGA2_OCI_PUBLIC_URL=https://<host>:9443`。
  - 使用生成的 CA 验证外部 HTTPS 端点（**注意**：若向导中填写了自定义域名，此处 `HOST` 必须使用该域名而不能用 IP，否则 Nginx 会因 `server_name` / SAN 校验返回错误）：
    ```bash
    HOST=192.168.1.50   # 若安装了自定义域名，则设为该域名
    curl --cacert "$SECRETS/ca/ca.crt" -fsS "https://$HOST:8443/api/health" | jq .
    curl --cacert "$SECRETS/ca/ca.crt" -fsS "https://$HOST:9443/api/v1/status"
    # 校验外部网关屏蔽 /api/internal/*（必须返回 404）
    curl --cacert "$SECRETS/ca/ca.crt" -s -o /dev/null -w '%{http_code}\n' -X POST "https://$HOST:8443/api/internal/collab/access"
    # 校验非 WebSocket 请求访问 /collab 被拒绝（返回 426）
    curl --cacert "$SECRETS/ca/ca.crt" -s -o /dev/null -w '%{http_code}\n' "https://$HOST:8443/collab"
    ```

### `T-INST-07`（P1）：飞书企业登录模式安装与向导行为核对

- **目的**：核对飞书 SSO 模式下的配置生效及安装器联动规则。
- **关键事实说明**：`deploy-local.sh` 第 1 步应用设置菜单中**没有**交互式的「开启飞书登录」切换开关（仅包含站点名称、Google、GitHub、邮件、管理员邮箱、AI、测试账号、Git SSH）。飞书模式是通过在 Compose / 覆盖文件中配置 `AUTH_MODE=enterprise`、`AUTH_PROVIDER=feishu`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`ENTERPRISE_OTP_HMAC_KEY`（43 字符 base64url，**一经使用不可轮换**）来启用的。如需本地使用 `FEISHU_PROVIDER=simulator` + `FEISHU_SIMULATOR_ORIGIN` 模拟器测试，请注意官方发布镜像 `apps/web/Dockerfile` 预设 `NODE_ENV=production`，而模拟器仅在 `NODE_ENV=development` 或 `test` 下放行，需自行构建 dev/test 运行时镜像或使用真实飞书凭据。
- **测试步骤**：
  1. 在覆盖或测试 Compose 中预先写入飞书环境变量后，再次执行 `./deploy-local.sh <compose.yml>`。
  2. 观察第 1 步向导对默认测试账号的处理。
- **预期结果**：
  - 安装器检测到已有飞书登录配置后，会自动禁用并跳过本地 `tester` 测试账号创建（`MEGA2_TEST_ACCOUNT` 置为关闭），避免产生无效的密码登录账号。
  - 若环境变量中配置了无效的 `AUTH_MODE` / `AUTH_PROVIDER` 组合（例如 `AUTH_MODE=enterprise` 但未设 `AUTH_PROVIDER=feishu`，或设为 `maintenance` 会报 `INVALID_AUTH_PROVIDER`；未知的 `AUTH_MODE` 配有效 provider 会报 `INVALID_AUTH_MODE`），`megaui-next` 启动阶段即 fail-closed 拒绝启动。

---

## 4. 阶段 2：Mega2 核心与可选服务面测试

本阶段按部署形态分别验证 Mega2 自身的所有协议、API 与扩展服务。下面先提供两类栈各自的**前置环境准备脚本**，请根据当前运行模式二选一（局域网 HTTPS 下请将 `BASE`/`WEB` 改为 `https://<host>:9443` / `https://<host>:8443`，并设置 `CURL_TLS=(--cacert "$SECRETS/ca/ca.crt")` 与 `git config --global http.sslCAInfo "$SECRETS/ca/ca.crt"`）：

**场景 A：`megaui`（`review` 模式）通用变量初始化：**

```bash
BASE=http://127.0.0.1:9000      # LAN HTTPS: https://<host>:9443
WEB=http://127.0.0.1:7001       # LAN HTTPS: https://<host>:8443
WORK=$(mktemp -d)
DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
PROJECT="${PROJECT:-mega2}"     # deploy-local.sh 实际选定的项目名
SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
  "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
[ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
  "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
CURL_TLS=()                     # LAN HTTPS: CURL_TLS=(--cacert "$SECRETS/ca/ca.crt")

TEST_EMAIL=$(jq -r '.email' "$SECRETS/test-account.json")
TEST_PASS=$(jq -r '.password' "$SECRETS/test-account.json")
TEST_TOKEN=$(jq -r '.http_token' "$SECRETS/test-account.json")
COOKIE_JAR="$WORK/tester.cookies"
AUTH=(-H "Authorization: Bearer $TEST_TOKEN")
GIT_AUTH_ARGS=(-c "http.extraHeader=Authorization: Bearer $TEST_TOKEN")

# 获取 tester 的浏览器会话 Cookie（用于 review 模式的会话类 HTTP API）
jq -n --arg email "$TEST_EMAIL" --arg password "$TEST_PASS" '{email:$email,password:$password}' |
  curl -fsS "${CURL_TLS[@]}" -c "$COOKIE_JAR" -H "Origin: $WEB" -H 'Content-Type: application/json' \
    --data-binary @- "$WEB/api/auth/sign-in/email" | jq '.user | {name, email}'
```

**场景 B：`storage-only`（`trunk` 模式）通用变量初始化：**

```bash
BASE=http://127.0.0.1:9000      # LAN HTTPS: https://<host>:9443
WORK=$(mktemp -d)
DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
PROJECT="${PROJECT:-mega2}"     # deploy-local.sh 实际选定的项目名
SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
  "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
[ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
  "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
CURL_TLS=()                     # LAN HTTPS: CURL_TLS=(--cacert "$SECRETS/ca/ca.crt")

# 本机回环 push_auth=none（无 push-token 文件）；局域网共享栈使用 secrets/<project>/push-token
if [ -f "$SECRETS/push-token" ]; then
  PUSH_TOKEN=$(tr -d '\r\n' < "$SECRETS/push-token")
  AUTH=(-H "Authorization: Bearer $PUSH_TOKEN")
  GIT_AUTH_ARGS=(-c "http.extraHeader=Authorization: Bearer $PUSH_TOKEN")
else
  AUTH=()
  GIT_AUTH_ARGS=()
fi
```

---

### `T-M2-01`（P0）：健康检查、状态接口与 OpenAPI / Swagger UI

- **测试步骤**：
  ```bash
  curl -i -sS "${CURL_TLS[@]}" "$BASE/api/v1/status"
  curl -fsS "${CURL_TLS[@]}" "$BASE/api/openapi.json" | jq '{openapi, title: .info.title, paths_count: (.paths | keys | length)}'
  curl -sS "${CURL_TLS[@]}" -o /dev/null -w '%{http_code}\n' "$BASE/swagger-ui/"
  ```
- **预期结果**：
  - `/api/v1/status` 返回 HTTP `200` 及 JSON 字符串 `"http ready"`（注：OpenAPI schema 中该接口历史标注为 `text/plain`，以实际 JSON 响应为准）。
  - `/api/openapi.json` 返回 `200` 完整 OpenAPI 文档，且能反映当前 `OCI`、`Artifacts`、`Traces` 等模块的挂载状态。
  - `/swagger-ui/` 可正常访问（`200` 或重定向至 Swagger 页面）。

### `T-M2-02`（P0）：Git Smart HTTP（`review` 模式 — 推送生成/更新 CL）

- **前置条件**：已执行**场景 A** 初始化，处于 `megaui` 栈（`MEGA_MONOREPO__PUSH_POLICY=review`），持有有效 `TEST_TOKEN`，且 `tester` 已获 `/project` 写权限。注意将 `"${GIT_AUTH_ARGS[@]}"` 放在子命令之前（确保在关闭匿名访问的 LAN HTTPS 下也能鉴权克隆与 `ls-remote`）。
- **测试步骤**：
  ```bash
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" 'refs/cl/*' | sort > "$WORK/cl-before"
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" 'refs/heads/*' | sort > "$WORK/heads-before"

  git "${GIT_AUTH_ARGS[@]}" clone "$BASE/project" "$WORK/review-clone"
  git -C "$WORK/review-clone" config user.name 'tester'
  git -C "$WORK/review-clone" config user.email "$TEST_EMAIL"
  printf 'review smoke %s\n' "$(date +%s)" > "$WORK/review-clone/m2-review.txt"
  git -C "$WORK/review-clone" add m2-review.txt
  git -C "$WORK/review-clone" commit -m 'test: review git http push'

  # 使用 tester 的 Mono PAT 推送新分支（推 HEAD:refs/heads/main 同样进入 CL 流程）
  git -C "$WORK/review-clone" "${GIT_AUTH_ARGS[@]}" push origin HEAD:refs/heads/it-review-smoke

  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" 'refs/cl/*' | sort > "$WORK/cl-after"
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" 'refs/heads/*' | sort > "$WORK/heads-after"
  comm -13 "$WORK/cl-before" "$WORK/cl-after"
  diff -u "$WORK/heads-before" "$WORK/heads-after"
  ```
- **预期结果**：
  - 推送命令退出码为 `0`；输出中打印生成的新 Change List 链接（12 位短码）。
  - `comm -13` 显示新增一条 `refs/cl/<link>` 引用。
  - `diff -u` 显示公开分支 `refs/heads/*` **未直接变更**（在 `review` 模式下，推送不会立即推进 `main` 或创建公开 feature 分支，必须等待 CL 合并后才推进 `main`）。
  - 补充验证：再提交一次新 commit 并推送同一引用或 `HEAD:refs/heads/main`，会更新对应 Open CL（若推无新变更的空链则无新 CL 产生）。注：`mega2` 的引用分类器将非 `refs/tags` 的引用均按分支处理，**不提供**独立于普通分支的 Gerrit `refs/for/` 解析器。

### `T-M2-03`（P0）：Git Smart HTTP（`storage-only` 模式 — 直推 `main`）

- **前置条件**：已执行**场景 B** 初始化，处于 `storage-only` 栈（`T-INST-05`）。
- **测试步骤**：
  ```bash
  git "${GIT_AUTH_ARGS[@]}" clone "$BASE/project" "$WORK/trunk-clone"
  git -C "$WORK/trunk-clone" config user.name 'Trunk Tester'
  git -C "$WORK/trunk-clone" config user.email 'trunk@mega2.local'
  printf 'trunk smoke %s\n' "$(date +%s)" > "$WORK/trunk-clone/m2-trunk.txt"
  git -C "$WORK/trunk-clone" add m2-trunk.txt
  git -C "$WORK/trunk-clone" commit -m 'test: trunk single commit'
  git -C "$WORK/trunk-clone" "${GIT_AUTH_ARGS[@]}" push origin HEAD:refs/heads/main

  # 验证拒绝非 main 分支与客户端 tag 推送（核对服务端拒绝信息且远端引用未变）
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" > "$WORK/trunk-refs-before"
  ! git -C "$WORK/trunk-clone" "${GIT_AUTH_ARGS[@]}" push origin HEAD:refs/heads/feature-invalid 2>&1 | tee "$WORK/reject-branch.log"
  git -C "$WORK/trunk-clone" tag v0.0.1-client-reject
  ! git -C "$WORK/trunk-clone" "${GIT_AUTH_ARGS[@]}" push origin refs/tags/v0.0.1-client-reject 2>&1 | tee "$WORK/reject-tag.log"
  git "${GIT_AUTH_ARGS[@]}" ls-remote "$BASE/project" > "$WORK/trunk-refs-after"
  diff -u "$WORK/trunk-refs-before" "$WORK/trunk-refs-after"
  ```
- **预期结果**：
  - 推送 `refs/heads/main` 成功并直接推进 `origin/main`（注：若一次推送多个 commit，Monorepo 子路径会执行 squash 合并，推送后需 `git fetch && git reset --hard origin/main` 对齐远端）。
  - 非 `main` 分支和客户端 Tag 均被服务端协议拒绝（非 401/TLS 误报），且 `diff -u` 确认远端引用未变。
  - 在 `push_auth=token` 模式下，不带 Token 推送返回 `401`，带越权路径 Token 返回 `403`。

### `T-M2-04`（P1）：Monorepo 路径策略、路径初始化（Provision）与 ImportRepo

- **目的**：验证子目录初始化、非法路径拦截、`/third-party` 导入仓库生命周期及只读 View 边界。
- **测试步骤**（在 `storage-only` 栈**场景 B** 下执行）：
  1. 向未初始化的允许根目录下创建子路径并验证规范路径约束：
     ```bash
     # 合法根目录下初始化子路径（仅 trunk/storage-only 模式挂载该路由）
     curl -fsS "${CURL_TLS[@]}" -X POST "${AUTH[@]}" -H 'Content-Type: application/json' \
       -d '{"path":"/project/it-subpath"}' "$BASE/api/v1/path/provision" | jq .
     # 校验非法路径（如含 .. 或末尾斜杠或保留根 .view）返回 400
     curl -sS "${CURL_TLS[@]}" -o /dev/null -w '%{http_code}\n' -X POST "${AUTH[@]}" -H 'Content-Type: application/json' \
       -d '{"path":"/project/../bad"}' "$BASE/api/v1/path/provision"
     ```
  2. 测试 ImportRepo（仅允许在 `/third-party` 下直接推 Git 分支与 Tag）及清理 API（仅 trunk）：
     ```bash
     mkdir -p "$WORK/import-repo" && git -C "$WORK/import-repo" init -b main
     git -C "$WORK/import-repo" config user.name 'Importer'
     git -C "$WORK/import-repo" config user.email 'imp@mega2.local'
     echo "vendor" > "$WORK/import-repo/README.md"
     git -C "$WORK/import-repo" add README.md && git -C "$WORK/import-repo" commit -m 'import init'
     git -C "$WORK/import-repo" tag v1.0.0
     git -C "$WORK/import-repo" "${GIT_AUTH_ARGS[@]}" push "$BASE/third-party/demo-import.git" HEAD:refs/heads/main refs/tags/v1.0.0
     ```
- **预期结果**：
  - `/api/v1/path/provision` 返回 `200` 且 `req_result: true`、`data.path: "/project/it-subpath"`；之后可直接对 `$BASE/project/it-subpath` 进行 clone/push（注意：直接向未初始化的子路径推送从零开始的历史会报 `MONO_PATH_UNINITIALIZED`）。
  - 非法路径（`.`、`..`、末尾 `/`、`.view`/`.filter` 保留目录）返回 `400`。
  - `/third-party/demo-import.git` 允许同时推送分支与 Tag（若在 `token` 模式下需要有对应路径授权的 Token）；移除接口 `POST /api/v1/import-repo/remove`（请求体 `{"path":"/third-party/demo-import"}`）仅存在于 trunk 模式且**强制要求带作用域的 Token 鉴权**（即使在 `push_auth=none` 模式下未授权调用也会返回 `403`）。
  - （可选）`Views` 接口（`POST /api/v1/views`、`GET /api/v1/views?name=...`）仅当 `trunk` 模式且 `views.enabled=true` 时挂载，默认配置为关闭。

### `T-M2-05`（P0）：Git SSH 协议（`2222` 端口）与模式写策略校验

- **前置条件**：安装时已开启 SSH（默认 `2222`），本地已生成 SSH 密钥（如 `~/.ssh/id_ed25519`），且公钥已通过 `MEGA2_TEST_SSH_PUBKEY` 或 MegaUI `Settings → SSH Keys` / API 绑定到 `tester`。
- **测试步骤**：
  ```bash
  SSH_KEY="$HOME/.ssh/id_ed25519"
  SSH_HOST="127.0.0.1"   # 局域网模式改为网关 IP 或域名
  GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" \
    git clone "ssh://git@${SSH_HOST}:2222/project" "$WORK/ssh-clone"
  GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" \
    git -C "$WORK/ssh-clone" fetch origin

  # 提交新更改尝试 SSH push
  git -C "$WORK/ssh-clone" config user.name 'tester'
  git -C "$WORK/ssh-clone" config user.email 'tester@mega2.local'
  echo "ssh test $(date +%s)" > "$WORK/ssh-clone/ssh-test.txt"
  git -C "$WORK/ssh-clone" add ssh-test.txt
  git -C "$WORK/ssh-clone" commit -m 'test: ssh push'
  GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" \
    git -C "$WORK/ssh-clone" push origin HEAD:refs/heads/it-ssh-smoke
  ```
- **预期结果**：
  - `clone` 和 `fetch` 在两种模式下均可正常拉取代码。
  - **在 `megaui`（`review` + 向导开启 SSH）模式下**：由于向导设置了 `MEGA_GIT__SSH_RECEIVE_PACK=true`，SSH `push` 成功进入 CL 流程，生成对应 `refs/cl/*`。移除该用户 SSH 公钥（或使用未绑定私钥）后再连接，认证应失败。
  - **在 `storage-only`（`trunk`）模式下**：普通代码 `MEGA_GIT__SSH_RECEIVE_PACK` 强制为 `false`，上述 `push` 必然被拒并返回非零退出码（仅允许经过鉴权的 `refs/libra/traces` 推送例外，普通代码 SSH 严格只读）。注意：本机回环 `storage-only` 开启了 `anonymous_access=true`，因此普通读操作允许 `auth_none`，即未绑密钥也可匿名 clone/fetch，密钥拦截仅在非匿名配置或 `review` 下生效。

### `T-M2-06`（P1）：Git LFS 大文件上传与拉取

- **测试步骤**：
  ```bash
  # 在已克隆且可写的工作副本中（先按场景 A 或场景 B 配置 GIT_AUTH_ARGS）
  cd "$WORK/review-clone"   # storage-only 使用 "$WORK/trunk-clone"
  git lfs install --local
  git lfs track '*.bin'
  dd if=/dev/urandom of=sample-lfs.bin bs=1024 count=256 status=none
  EXPECTED_SHA=$(shasum -a 256 sample-lfs.bin | awk '{print $1}')
  git add .gitattributes sample-lfs.bin
  git commit -m 'test: add lfs binary'
  git "${GIT_AUTH_ARGS[@]}" push origin HEAD:refs/heads/it-lfs-smoke

  # 如果是 review 模式，先在 MegaUI 中合入该 CL（见 T-UI-04），再重新克隆验证：
  # 如果是 storage-only 模式，改为推 HEAD:refs/heads/main 后直接重新克隆验证：
  # git "${GIT_AUTH_ARGS[@]}" clone "$BASE/project" "$WORK/lfs-verify"
  # shasum -a 256 "$WORK/lfs-verify/sample-lfs.bin"
  ```
- **预期结果**：
  - `git push` 过程自动触发 LFS Batch/Upload（`/info/lfs` / `/api/v1/lfs`）并成功上传对象；
  - 合入（review）或直推（trunk）后，新克隆出的 `sample-lfs.bin` SHA-256 校验值与 `$EXPECTED_SHA` 完全一致；
  - 写鉴权策略与普通 Git HTTP 保持一致（`token` / `review` 未授权写请求返回 `401`）。

### `T-M2-07`（P0）：HTTP 文件浏览、API 写入与 Git Tags 接口

- **模式行为说明**：
  - 在 `storage-only`（`trunk`）下，`/api/v1/create-entry` 与 `/api/v1/edit/save` 直接落地到 `main`，后续紧跟 `/blob`（不传 `refs`）可直接读出最新内容；
  - 在 `review`（`megaui`）下，`/create-entry` **只产生/复用 CL 而不推进 `main`**，因此必须先合入该 CL（或指定对应 ref）再直接从 `main` 读取 `/blob` 和发起 `/edit/save`。
- **测试步骤**：
  1. **只读浏览（两模式通用；如在关闭匿名的 HTTPS 下请带 `-b "$COOKIE_JAR"` 或 `${AUTH[@]}`）**：
     ```bash
     curl -fsS "${CURL_TLS[@]}" -b "$COOKIE_JAR" "$BASE/api/v1/tree?path=/project" | jq '{req_result, items: (.data.tree_items | length)}'
     curl -fsS "${CURL_TLS[@]}" -b "$COOKIE_JAR" "$BASE/api/v1/tree/commit-info?path=/project" | jq '.req_result'
     curl -fsS "${CURL_TLS[@]}" -b "$COOKIE_JAR" "$BASE/api/v1/latest-commit?path=/project" | jq '.req_result'
     ```
  2. **产品 API 写文件与在线编辑保存（推荐在 `storage-only` 直接验证落地，或在 `review` 创建后先合入 CL）**：
     ```bash
     # 若在 review 模式测试，将 ${AUTH[@]} 替换为 -b "$COOKIE_JAR"
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"is_directory":false,"name":"api-smoke.txt","path":"/project","content":"line 1\n","skip_build":true}' \
       "$BASE/api/v1/create-entry" | jq .

     # 【仅 review 模式需先合入上一步返回的 data.cl_link】：
     # curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X POST "$BASE/api/v1/cl/<cl_link>/merge" | jq .

     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" --get --data-urlencode 'path=/project/api-smoke.txt' "$BASE/api/v1/blob" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"path":"/project/api-smoke.txt","content":"line 1\nline 2\n","commit_message":"api edit","skip_build":true}' \
       "$BASE/api/v1/edit/save" | jq .

     # 仅 review 模式可用：diff-preview
     # curl -fsS "${CURL_TLS[@]}" -b "$COOKIE_JAR" -X POST -H 'Content-Type: application/json' \
     #   -d '{"path":"/project/api-smoke.txt","content":"preview change\n"}' \
     #   "$BASE/api/v1/edit/diff-preview" | jq '.req_result'
     ```
  3. **Git Tags API（未传 `path_context` 时默认校验根路径 `/`；在 `review + enforce` 下需使用根管理员会话 `$ADMIN_JAR` 读写，而在 `storage-only` 下按 `${AUTH[@]}` 验证）**：
     ```bash
     # 以下示例以拥有 / 权限的会话或 trunk 凭据执行（review enforce 下替换 "${AUTH[@]}" 为 -b "$ADMIN_JAR"）
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" -X POST -H 'Content-Type: application/json' \
       -d '{"name":"it-api-tag","message":"integration tag","tagger_name":"tester","tagger_email":"tester@mega2.local"}' \
       "$BASE/api/v1/tags" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/api/v1/tags/list?page=1&per_page=50&path=/" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/api/v1/tags/it-api-tag" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" -X DELETE "$BASE/api/v1/tags/it-api-tag" | jq .
     # 删除后再查应返回 404；向 GET-only 的 /tags/list 发 POST 应返回 405
     curl -sS "${CURL_TLS[@]}" "${AUTH[@]}" -o /dev/null -w '%{http_code}\n' "$BASE/api/v1/tags/it-api-tag"
     curl -sS "${CURL_TLS[@]}" "${AUTH[@]}" -o /dev/null -w '%{http_code}\n' -X POST "$BASE/api/v1/tags/list"
     ```
- **预期结果**：
  - `create-entry` / `edit/save` 返回 HTTP `200` 且 `req_result: true`；在 `storage-only` 下 `cl_link` 为空且内容直接落地；在 `review` 下返回非空 `cl_link`。
  - Tag 创建/列表/查询/删除均返回 `200` 且 `req_result: true`，删除后再次 `GET` 返回 `404`，`POST /api/v1/tags/list` 返回 `405`（在 `review + enforce` 下若用普通 `tester` 对根目录 `/` 建 Tag 应被拒绝）。

### `T-M2-08`（P0）：Cedar 访问控制与即时吊销（`review` + `enforce`）

- **前置条件**：
  - 使用**开启了 `MEGA_CEDAR__ENFORCEMENT=enforce`** 的环境（局域网 HTTPS 安装默认自动开启；本机回环 Compose 默认为 `off`，如需在本机测 Cedar 拒绝效果，需在覆盖配置中将 `MEGA_CEDAR__ENFORCEMENT` 设为 `enforce` 并重启 `mega2`）。
  - 准备：
    1. **Root Admin 会话（`$ADMIN_JAR`）**：在 MegaUI 注册一个 **Name** 等于 `MEGA_MONOREPO__ADMIN`（默认 `mega2`）的用户并登录保存 Cookie；
    2. **隔离的非管理员测试用户（`$NON_ADMIN`）**：在 MegaUI 另建一个普通用户（确保其**不在** `admin` 组、也**没有任何**祖先目录 `/` 或 `/project` 的继承写权限，避免把 `tester` 的既有 `/project` 权限混入本用例），保存其会话 `$USER_JAR`、在 Settings 生成的 PAT `$USER_PAT` 与绑定的 SSH 私钥 `$USER_SSH_KEY`；
    3. **已初始化存在的目标路径**（如 `/project/acl-demo`，先用管理员在 MegaUI/API 合入一个占位文件使其存在于 `main`，避免将未初始化路径错判为 ACL 拒绝）。
- **测试步骤**：
  1. 查询当前 Cedar ACL 并创建测试用户组与私有仓库规则（**注意**：正式挂载的路由为 `/api/v1/admin/cedar/*`，`group_router.rs` 中的 `/admin/groups` 未挂载；`RepoRequest.admins` 必须填**组名**如 `"admin"`，不可填用户名 `"mega2"`）：
     ```bash
     curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" "$BASE/api/v1/admin/cedar" | jq '.data | {revision, enforcement, dirty, root_admins}'

     # 创建只读组与可写组
     jq -n --arg u "$NON_ADMIN" '{parents:[],members:[$u]}' |
       curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X PUT -H 'Content-Type: application/json' --data-binary @- \
       "$BASE/api/v1/admin/cedar/groups/it_readers" | jq .
     jq -n --arg u "$NON_ADMIN" '{parents:[],members:[$u]}' |
       curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X PUT -H 'Content-Type: application/json' --data-binary @- \
       "$BASE/api/v1/admin/cedar/groups/it_writers" | jq .

     # 绑定私有路径 ACL（admins 填写组名 "admin"）
     curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X PUT -H 'Content-Type: application/json' \
       -d '{"path":"/project/acl-demo","is_private":true,"admins":"admin","maintainers":"it_writers","readers":"it_readers"}' \
       "$BASE/api/v1/admin/cedar/repos" | jq .
     ```
  2. 授权态验证：使用 `$USER_JAR` 调用 `POST /api/v1/create-entry` 写入 `/project/acl-demo` 返回 `200`；使用 `$USER_PAT`（Git HTTP）与 `$USER_SSH_KEY`（Git SSH）推送新提交至 `/project/acl-demo` 均成功建立 CL。
  3. **吊销写权限并立即验证（不重启服务）**：
     ```bash
     # 清空写组（保留 it_readers）
     curl -fsS "${CURL_TLS[@]}" -b "$ADMIN_JAR" -X PUT -H 'Content-Type: application/json' \
       -d '{"parents":[],"members":[]}' "$BASE/api/v1/admin/cedar/groups/it_writers" | jq .

     # 立即发下一个 HTTP API 写请求 → 必须返回 403
     curl -sS "${CURL_TLS[@]}" -b "$USER_JAR" -o "$WORK/acl-after.json" -w '%{http_code}\n' \
       -H 'Content-Type: application/json' \
       -d '{"is_directory":false,"name":"after-revoke.txt","path":"/project/acl-demo","content":"deny","skip_build":true}' \
       "$BASE/api/v1/create-entry"
     ```
  4. 同样在未重启情况下，立即使用该用户提交新 commit 分别尝试 Git HTTP Push 与 Git SSH Push；随后（可选）再清空 `it_readers` 验证私有路径读操作（`tree` / `git ls-remote`）亦立即被拒。
- **预期结果**：
  - Cedar 更新成功时服务内部原子切换 `EntitySnapshot` 并清理 Redis 缓存，**无需重启**。
  - 移除写组后：HTTP API 下一次写请求立即返回 `403`；Git HTTP Push 返回 `403`/拒绝；Git SSH Push 返回授权拒绝并退出非零；`git ls-remote` 确认无新 `refs/cl/*` 生成；同时由于仍在 `it_readers` 中，读操作保持放行；若再移除 `it_readers`，私有路径读操作也立即被拒。
  - 并发校验：携带过期 `expected_revision` 修改 Cedar 应返回 `409`。

### `T-M2-09`（P1）：OCI 容器镜像仓库（`/v2/`）

- **说明**：只要 `MEGA_OCI__ENABLED=true`（官方栈默认开启），无论 `storage-only` 还是 `review` 模式都会挂载 `/v2/`。在启用鉴权的栈（`review`、`storage-only token` 或 LAN HTTPS）上，`docker` 客户端与 `curl` 请求均须携带凭据（在 HTTPS 下 Docker 宿主机须已信任 `ca/ca.crt`）；注意本机无鉴权匿名回环下 `/v2/` 返回 `200` 并不证明 Docker 登录凭据被校验。在 `storage-only token` 模式下若使用用户 PAT，镜像仓库路径还受用户命名空间规则约束（而静态 Push Token 按路径范围授权）。
- **测试步骤**：
  1. **常规推拉与目录检查**（无鉴权回环下 `${AUTH[@]}` 为空，鉴权栈带 Token/PAT）：
     ```bash
     curl -i -sS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/v2/"
     # 若为鉴权栈（review / token / HTTPS），先登录（将 REGISTRY 设为 127.0.0.1:9000 或 <host>:9443）：
     REGISTRY=127.0.0.1:9000
     printf '%s\n' "$TEST_TOKEN" | docker login -u tester --password-stdin "$REGISTRY"

     docker pull alpine:3.21
     docker tag alpine:3.21 "$REGISTRY/project/alpine:it-test"
     docker push "$REGISTRY/project/alpine:it-test"
     docker rmi "$REGISTRY/project/alpine:it-test"
     docker pull "$REGISTRY/project/alpine:it-test"
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/v2/project/alpine/tags/list" | jq .
     curl -fsS "${CURL_TLS[@]}" "${AUTH[@]}" "$BASE/v2/_catalog" | jq .
     ```
  2. **单层/分块上限测试（`MEGA2_OCI_MAX_LAYER_SIZE`）**（在将上限设为 `1M` 的测试实例上）：
     ```bash
     curl -fsS "${CURL_TLS[@]}" -D "$WORK/oci.headers" -o /dev/null -X POST "${AUTH[@]}" \
       "$BASE/v2/project/audit/blobs/uploads/"
     LOCATION=$(awk 'tolower($1)=="location:" {gsub("\r", "", $2); print $2}' "$WORK/oci.headers")
     test -n "$LOCATION"
     case "$LOCATION" in http://*|https://*) UPLOAD="$LOCATION" ;; /*) UPLOAD="$BASE$LOCATION" ;; esac
     # 发送 1 MiB + 1 字节的 chunk
     head -c 1048577 /dev/zero | curl -sS "${CURL_TLS[@]}" -o "$WORK/oci-err.json" -w '%{http_code}\n' \
       -X PATCH "${AUTH[@]}" -H 'Content-Type: application/octet-stream' --data-binary @- "$UPLOAD"
     cat "$WORK/oci-err.json"
     ```
  3. **关闭 OCI 验证**：重跑 `./deploy-local.sh` 在 OCI 菜单选择关闭后，检查 `/api/openapi.json` 不含 `/v2` 路径，且 `GET /v2/` 返回 `404`。
- **预期结果**：
  - 开启且鉴权通过时 `/v2/` 返回 `200` 及 `Docker-Distribution-API-Version: registry/2.0`（未授权写返回 `401` + `WWW-Authenticate`）；`POST` 创建上传返回 `202` 且带非空 `Location`。
  - 镜像推送、拉取、`tags/list` 与 `_catalog` 均正常返回；MegaUI `/workspace/images` 页面同步可见该镜像。
  - 超出上限（1,048,577 字节）的分块上传被拒绝（Handler 单元测试断言 `400 SIZE_INVALID`，完整服务端下可能由外层请求体限制层拦截并记录实际返回码）。

### `T-M2-10`（P1）：Build Artifacts 构建产物存储与预签名直传

- **前置条件与鉴权区分**：`MEGA_ARTIFACTS__ENABLED=true`（默认开启）。
  - 在 `storage-only` 模式下使用 `${AUTH[@]}`（匿名或静态 Push Token Bearer）；
  - 在 `review + enforce` 模式下，`discovery`/`GET`/`HEAD` 使用 `OptionalSessionUser` 校验 `ViewRepo`，**单靠 PAT 不能替代浏览器会话 Cookie**，因此 `review` 模式下请统一使用 `-b "$COOKIE_JAR"`（或将下例中的 `ART_AUTH` 设为 `(-b "$COOKIE_JAR")`）。
  - macOS 宿主机需能解析 `mega2-rustfs.orb.local:9000`，Linux 需能访问 `127.0.0.1:29000`，局域网 HTTPS 需信任 CA 且使用 `10443`（直传预签名 URL 同样传 `${CURL_TLS[@]}`）。**严禁修改预签名 URL 的 Host**（Host 参与 SigV4 签名）。
- **测试步骤**：
  ```bash
  ART="$BASE/api/v1/repos/project/artifacts"
  ART_AUTH=("${AUTH[@]}")    # review 模式下改为 ART_AUTH=(-b "$COOKIE_JAR")
  OID=$(uuidgen | tr 'A-Z' 'a-z')
  SET_ID="it-$OID"
  printf 'artifact integration test\n' > "$WORK/artifact.txt"
  SIZE=$(wc -c < "$WORK/artifact.txt" | tr -d ' ')

  curl -fsS "${CURL_TLS[@]}" "${ART_AUTH[@]}" "$ART/discovery" | jq '{protocol_version, transfers}'

  jq -n --arg oid "$OID" --argjson size "$SIZE" \
    '{namespace:"it",object_type:"snapshot",intent:"upload",objects:[{path:"artifact.txt",oid:$oid,size:$size,content_type:"text/plain"}]}' |
    curl -fsS "${CURL_TLS[@]}" "${ART_AUTH[@]}" -H 'Content-Type: application/json' --data-binary @- "$ART/batch" > "$WORK/batch.json"

  UPLOAD_URL=$(jq -r '.objects[0].actions.upload.href' "$WORK/batch.json")
  CTYPE=$(jq -r '.objects[0].actions.upload.header["Content-Type"] // "application/octet-stream"' "$WORK/batch.json")

  # 必须原样使用返回的 URL 和 Header 直传对象存储（期望返回 2xx，如 200 或 204）
  curl -fsS "${CURL_TLS[@]}" -o /dev/null -w '%{http_code}\n' -X PUT -H "Content-Type: $CTYPE" \
    --data-binary @"$WORK/artifact.txt" "$UPLOAD_URL"

  jq -n --arg oid "$OID" --arg set "$SET_ID" --argjson size "$SIZE" \
    '{namespace:"it",object_type:"snapshot",artifact_set_id:$set,files:[{path:"artifact.txt",oid:$oid,size:$size}]}' |
    curl -fsS "${CURL_TLS[@]}" "${ART_AUTH[@]}" -H 'Content-Type: application/json' --data-binary @- "$ART/commit" |
    jq -e --arg set "$SET_ID" '.status == "ok" and .artifact_set_id == $set and .missing_objects == []'

  curl -sSI "${CURL_TLS[@]}" "${ART_AUTH[@]}" "$ART/objects/$OID" | head -n 5
  curl -sS "${CURL_TLS[@]}" "${ART_AUTH[@]}" -o /dev/null -w '%{http_code}\n' "$ART/objects/$OID"
  curl -fsSL "${CURL_TLS[@]}" "${ART_AUTH[@]}" -o "$WORK/artifact-dl.txt" "$ART/objects/$OID"
  cmp "$WORK/artifact.txt" "$WORK/artifact-dl.txt"
  ```
- **预期结果**：
  - `discovery` 返回 `200`，包含 `"protocol_version": "artifacts/v1"` 且 S3 传输能力启用；`batch` 返回 `objects[0].exists: false` 与正确平台的预签名地址（macOS 指向 `mega2-rustfs.orb.local:9000`，Linux 指向 `127.0.0.1:29000`，HTTPS 网关指向 `https://<host>:10443`）；`PUT` 返回 `2xx`；`commit` 返回 `status: "ok"` 且 `missing_objects: []`。
  - `GET /objects/$OID` 不跟随重定向时返回 `302` 跳转签名地址，跟随重定向后下载字节与原文件完全一致；`HEAD` 返回 `200`。
  - **关闭开关校验**：在向导中关闭 Artifact 后，`/api/openapi.json` 不再包含 `/artifacts/` 路径，`/discovery` 返回 `404`。

### `T-M2-11`（P1）：Agent Traces 轨迹归档（默认关闭校验与启用后检索）

- **测试步骤**：
  1. **默认状态校验（标准 4 套 Compose 均未开启 Traces 且未设置 `server_id`）**：
     ```bash
     curl -sS "${CURL_TLS[@]}" -o /dev/null -w '%{http_code}\n' \
       "$BASE/.traces/by-scope/00000000-0000-4000-8000-000000000001.git/info/refs?service=git-upload-pack"
     curl -fsS "${CURL_TLS[@]}" "$BASE/api/openapi.json" | jq '[.paths | keys[] | select(startswith("/api/v1/traces/"))]'
     ```
     预期分别返回 `404` 和空数组 `[]`（即使 `push_auth=none` 也不放行未开启的 Traces）。
  2. **启用后专项校验**（需在测试环境显式配置 `[traces] enabled = true`、持久化的 UUID `server_id`、数据库 `pg_trgm` 扩展与 GIN 索引就绪（参考 `scripts/traces_pg_trgm_bootstrap.sh`），并准备包含真实自由/无 delta Trace 提交（含已知可搜索关键字，而非普通代码提交）的 `$TRACE_REPO` 与已绑定凭据、Target/Stream 作用域）：
     ```bash
     # 查询能力与目标解析
     curl -fsS "${CURL_TLS[@]}" -H "Authorization: Bearer $TRACE_TOKEN" "$BASE/api/v1/traces/capabilities" | jq .
     curl -fsS "${CURL_TLS[@]}" -H "Authorization: Bearer $TRACE_TOKEN" --get \
       --data-urlencode 'path=/project/demo' "$BASE/api/v1/traces/targets/resolve" | jq .

     # 1) HTTP 推送并拉取校验（必须设 pack.window=0 与 --no-thin，禁止 delta pack）
     git -C "$TRACE_REPO" config pack.window 0
     TRACE_URL="$BASE/.traces/by-scope/$STREAM_ID.git"
     git -C "$TRACE_REPO" -c "http.extraHeader=Authorization: Bearer $TRACE_TOKEN" \
       push --no-thin "$TRACE_URL" "$TRACE_REF:refs/libra/traces"
     git -C "$TRACE_REPO" -c "http.extraHeader=Authorization: Bearer $TRACE_TOKEN" -c protocol.version=2 \
       fetch "$TRACE_URL" refs/libra/traces:refs/libra/traces

     # 2) SSH 推送（对第二个 Stream 或新增 Trace 提交执行，避免重复推同一 OID 成空操作）与拉取校验（用户名固定 traces）
     SSH_TRACE="ssh://traces@127.0.0.1:2222/.traces/by-scope/$STREAM_ID_2.git"
     GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" git -C "$TRACE_REPO" \
       push --no-thin "$SSH_TRACE" "$TRACE_REF_2:refs/libra/traces"
     GIT_SSH_COMMAND="ssh -i $SSH_KEY -o IdentitiesOnly=yes" git -C "$TRACE_REPO" -c protocol.version=2 \
       fetch "$SSH_TRACE" refs/libra/traces:refs/libra/traces

     # 全文检索（等待后台索引构建就绪后测试；字面量匹配，%、_、\ 不作为通配符，查询上限 256 字节）
     curl -fsS "${CURL_TLS[@]}" -H "Authorization: Bearer $TRACE_TOKEN" --get \
       --data-urlencode "q=$KNOWN_TRACE_KEYWORD" "$BASE/api/v1/traces/streams/$STREAM_ID/search" | jq .
     ```
- **预期结果**：
  - `capabilities` 返回 `protocol: "libra-traces/v1"`、`server_id`；当 `pg_trgm` 与后台 GIN 索引均就绪后 `search_ready: true`（否则检索可能返回 `503`）。
  - HTTP 与 SSH（`traces@` 用户）均可真实推送并 fetch 回 `refs/libra/traces` 对象；越权作用域、含 delta 的包或非 `refs/libra/traces` 引用会被拒绝。
  - `/search` 仅做字面量检索并返回命中片段与会话检查点。

### `T-M2-12`（P1）：Libra CLI 联动与仓库既有自动化 Smoke 脚本

- **Libra 联动测试**（需已安装 `libra`）：
  ```bash
  # 打开远程目录浏览器（支持逐层浏览及带写凭据下的目录/Tag 基础操作）
  libra mega2 browser --server http://127.0.0.1:9000

  # 当准备好 Traces interop 夹具时：
  # libra agent push --mega2 --remote origin --target "$MEGA2_TRACES_INTEROP_TARGET" --token-file "$MEGA2_TRACES_INTEROP_TOKEN_FILE"
  # libra mega2 traces fetch --remote origin --stream "$MEGA2_TRACES_INTEROP_SCOPE" --token-file "$MEGA2_TRACES_INTEROP_TOKEN_FILE"
  ```
  注意：使用 Libra SSH 客户端连接时，路径通常需双斜杠（如 `ssh://git@127.0.0.1:2222//project`）。
- **既有自动化 Smoke 脚本（仅针对一次性测试栈）**：
  仓库 `scripts/` 目录下已内置多个针对 `storage-only` 或 `review` 夹具的脚本，阅读其头部说明并设置目标环境后可直接运行黑盒冒烟：
  - `scripts/git_protocol_smoke_storage_only.sh`、`scripts/git_protocol_smoke.sh`
  - `scripts/api_write_smoke_storage_only.sh`
  - `scripts/oci_smoke_storage_only.sh`、`scripts/oci_client_smoke_storage_only.sh`（注意：若守护进程或前置缺失可能会打印 `SKIP` 并退出 `0`，**不可将 `SKIP` 误判为 `PASS`**）
  - `scripts/artifacts_smoke_storage_only.sh`
  - `scripts/libra_smoke_storage_only.sh`、`scripts/libra_view_smoke.sh`
  - `MEGA2_TRACES_INTEROP=1 scripts/traces_interop_smoke.sh --case <http|ssh|agent|history|ref-reject>`（退出码：`0` 通过、`1` 失败、`2` 前置条件不满足）
- **其他可选/内部服务面提示**（供专项测试扩展）：
  - `review` 模式额外挂载 Webhook（`/api/v1/webhooks`）与 Buck 会话上传（`/api/v1/buck/session/*`）；
  - `/api/v2` 下挂载 MST/2 Snapshot 路由（未启用时 fail-closed）；
  - `storage-only` 挂载 GitHub 出站同步状态接口（须专用 Operator Token，非普通 Push Token）。

---

## 5. 阶段 3：MegaUI 全功能与前后端联调测试

本阶段在浏览器中（可辅以 `curl` 核对 BFF）按真实工作流验证 MegaUI 的所有功能域。默认本机地址 `http://127.0.0.1:7001`，局域网 HTTPS 地址 `https://<host>:8443`。

> **调用 MegaUI BFF 接口的 `curl` 规则（HSG-03 与 CSRF）：**
> 1. 浏览器登录后 Cookie 名为 `better-auth.session_token`（HTTPS 下为 `__Secure-better-auth.session_token`）。
> 2. 向 `/api/mega/*` 发送携带 Cookie 的请求时，**禁止**同时携带 `Authorization`、`Proxy-Authorization`、`x-api-key`、`x-mega-grant-id` 或 `x-mega-service-assertion`，否则会被人类会话解析器 `resolveWebActor` 当作未登录请求拦截并返回 `401`。
> 3. 所有 BFF 变更请求（`POST`/`PUT`/`PATCH`/`DELETE`）必须带上与 `APP_BASE_URL` / `BETTER_AUTH_URL` / `BETTER_AUTH_TRUSTED_ORIGINS` 精确匹配的 `Origin` 头（例如 `-H "Origin: http://127.0.0.1:7001"`），否则触发精确同源保护返回 `403 CSRF_ORIGIN_REJECTED`。

---

### `T-UI-01`（P0）：认证流程、Fail-Closed 门禁与账号生命周期

- **测试步骤**：
  1. **未登录拦截（Fail-Closed）与语言自动重定向**：
     ```bash
     curl -sI http://127.0.0.1:7001/ | grep -i location
     curl -sI -H 'Accept-Language: zh-CN' http://127.0.0.1:7001/ | grep -i location
     curl -sI http://127.0.0.1:7001/en/workspace | grep -i location
     curl -s http://127.0.0.1:7001/api/mega/home
     ```
     预期：`/` 按 Cookie 或 `Accept-Language` 302 跳转至 `/en` 或 `/zh-CN`；未登录访问 `/en/workspace` 302 跳转至 `/en/signin?callbackUrl=%2Fen%2Fworkspace`；API 未登录返回 `401`（`errors.auth.unauthorized`）。
  2. **使用默认 `tester` 账号登录**：
     - 打开 `http://127.0.0.1:7001/en/signin`（页面含 `Welcome back` 表单；仅当设置 OAuth 凭据时才出现 Google/GitHub 按钮）。
     - 输入邮箱 `tester@mega2.local` 及 `test-account.json` 中的密码（**注意：使用邮箱登录，而非用户名**），输入错误密码应提示 `Invalid email or password`。
     - 成功登录后跳转到 `/en/workspace`；已登录状态下再访问 `/en/signin` 应自动 302 跳回 `/en/workspace`。
  3. **注册、管理员激活与找回/重置密码（仅 `legacy` 模式）**：
     - 在无痕窗口打开 `/en/signup`，填写 Name（若想成为 Mega2 默认 Cedar 管理员，可将 Name 填为 `mega2`，邮箱填安装时设置的 `MEGAUI_SYSTEM_ADMIN_EMAILS` 中的管理员邮箱如 `admin@mega2.local`，密码 ≥ 8 位）点击 **Create account**。
     - 确认注册后直接自动登录（`requireEmailVerification` 为 `false`）；重复邮箱注册提示 **`User already exists. Please use another email`**（中文：**`用户已存在，请使用其他邮箱`**）。
     - 访问 `/en/forgot-password` 提交邮箱：在默认 Compose（`EMAIL_PROVIDER=test` 且 `NODE_ENV=production`）下邮件仅保存在进程内存且不输出日志/响应链接，仅可验证已发送确认卡片（`data-testid="forgot-password-card"`）；若需端到端测试 `/en/reset-password?token=...` 实际重置流程，需将 `EMAIL_PROVIDER` 配为 `smtp`（如接 Mailpit）或 `resend`（届时输入不一致的新密码提示 `The two passwords differ`）。
     - 测试 `POST /api/auth/delete-user` 与已退役路由 `/api/integrations/feishu/events` 均返回 `404`。
  4. **退出登录**：点击左下角头像菜单 → **Logout**，验证跳转回 `/en/signin`，再次刷新工作区被拦截。
  5. **（P1 · 飞书模式补充）**：在 `AUTH_MODE=enterprise` / `AUTH_PROVIDER=feishu` 环境下：
     - 访问 `/en/signin` 应 307 跳转至 `/en/signin/feishu`；输入工作邮箱点击 **Send code**，输入 8 位验证码完成登录；
     - 访问 `/en/signup`、`/en/forgot-password`、`/en/reset-password` 均应返回 `404 JSON`；
     - 在飞书模式下验证 8 小时会话上限，以及如果错误更换 `ENTERPRISE_OTP_HMAC_KEY` 会导致登录返回 `503 {"status":"unavailable"}`（`FEISHU_LOGIN_KEY_MISMATCH`）。

### `T-UI-02`（P0）：Workspace 首页、左侧导航、⌘K 命令面板与多语言/主题

- **测试步骤**：
  1. 登录后访问 `/en/workspace`：
     - 核对顶部 KPI 栏正好展示 **4 个磁贴**：`For my review`、`@me`、`My open issues`、`CI · main`（未配 Orion2 时显示 `Not configured`）。
     - 核对主卡片网格展示 **6 张卡片**：`CLs for my review`（或无待审时显示 `Recent changes`）、`Issues assigned to me`、`Activity`、`Latest release`、`Recent docs`、`Active channels`。（注意：`Agent Sessions` 卡片与 `QuickActions` 按钮栏当前版本不在页面渲染，属预期）。
  2. 核对左侧导航栏顺序：`Home`、`Inbox`（15s 轮询未读角标）、`Doc`、`Code`、`Tag`、`Change List`、`Issue`、`Images`，以及 `Favorites`、`Channels (+)`、`Chat (+)`；右侧栏显示在线用户（45s 内存心跳，重启清零）。
  3. **⌘K / Ctrl+K 命令面板**：按 `⌘K`（或点搜索按钮），输入已知 Issue 或 Doc 的标题关键词，验证按 `Issues` / `Change Lists` / `Docs` 分组列出结果，回车直达详情页（注：超长 CJK 搜索触发保护上限会返回 `503 SEARCH_CJK_SCALE_EXCEEDED`；`Settings → Shortcuts` 中展示的 `G C`/`G I`/`G L` 快捷键当前未绑定，仅 `⌘K` 生效）。
  4. **中英文与主题切换**：将浏览器 URL 路径前缀从 `/en/workspace` 手动改为 `/zh-CN/workspace`（当前应用内无语言切换按钮，通过 URL 前缀切换），确认全页中文正常显示（如「待我评审」「变更」）；在左下角账号菜单中切换 `Light / Dark / Follow system` 主题并刷新确认持久化。

### `T-UI-03`（P0）：Code 代码浏览与读写预览

- **测试步骤**：
  1. 访问 `/en/workspace/code`，确认根目录表格列出 `/project` 等目录（优先目录后文件按字母序）以及底部管理员配置的 Root README（若有）。
  2. 点击进入 `/project` 跳转到 `/en/workspace/code/project`，展开左侧懒加载目录树，打开源码文件（如 `.rs`/`.ts`）：
     - 验证行号、Shiki 语法高亮、选中行范围高亮及 **Copy** → **Copied!** 反馈。
  3. 打开一个 `README.md` 文件：验证默认打开 **Preview** 渲染标签页，在 URL 后追加 `?tab=code` 切换为源码视图，追加 `?tab=preview` 切回预览。
  4. 在仓库中推送一张合法小图片（如 `.png`，≤ 10 MiB）并在 `T-UI-04` **合入 CL 后**再于 Code 页面打开（`review` 模式下图片须合入 `main` 后才会出现在 `/workspace/code` 与 `code-image`），检查图片通过 `GET /api/mega/code-image?path=...` 正常渲染。
  5. 访问不存在路径 `/en/workspace/code/does/not/exist`：确认展示 `Path not found` 与 **Back to Code** 按钮。
  6. （`enforce` 模式）使用无某个私有目录读权限的用户访问该目录：确认 BFF `GET /api/mega/code-tree?path=<dir>` 返回 **`401` 或 `403`**（Mega2 Cedar 拒绝可能返回 401 或 403，BFF 透传对应状态码），页面展示通用不可用告警与 Retry。

### `T-UI-04`（P0）：Change Lists（CL）端到端协同流程

- **测试步骤**：
  1. 在终端使用 `tester` 推送新提交到 Mega2（触发 `T-M2-02` 生成一个 CL，并记录 `refs/cl/<link>`）。
  2. 刷新 `/en/workspace/cls`（列表直连 Mega2 实时拉取）：
     - 确认新 CL 出现在列表顶部；
     - 验证作用域筛选按钮（`All / Open / Merged / Closed`）、关键词搜索输入框和排序下拉框（`Recently updated` 等）。
  3. 点击进入 CL 详情页 `/en/workspace/cls/<publicId>`：
     - 核对 URL 为 **12 位区分大小写字母数字短码**；可通过 `curl -s -b "$COOKIE_JAR" "$WEB/api/mega/cls/<publicId>" | jq .data.number` 获取对应数字编号后访问旧数字链接，验证客户端自动重定向至规范 12 位短码，而错误大小写/不存在短码返回 `404`（畸形 ref 返回 `400 Invalid CL reference`）。
     - **Overview 概览页**：查看 **Merge requirements**（`{passed} of {total} passed`）；在 `[ci_checks] enabled=false` 的默认部署下，CI 条件被跳过，当 Mega2 返回 `MERGEABLE` 时显示 `Ready to merge` 与 **Merge CL** 按钮；发表一条 `@admin` 评审评论（验证对方 Inbox 收到通知）。
     - **Files changed 变更文件页**（`/files`）：使用左侧 `Filter files…` 过滤文件、切换 `Unified` / `Split` 差异视图、勾选文件为已阅，确认计数增加并显示 `Viewed progress is saved in this browser`（`localStorage` 按用户/CL/修订/范围隔离保存）。
     - **Revisions 修订页**（`/revisions`）：若同一 CL 有多次推送，选择 `from` / `to` 对比范围并跳转查看区间 Diff。
     - **Checks 页**（`/checks`）与 **Dependencies 页**（`/deps`）：未接入 Orion2 时 Checks 为空；调用 `curl -s -b "$COOKIE_JAR" -X POST -H "Origin: $WEB" -H "Idempotency-Key: $(uuidgen)" "$WEB/api/mega/cls/<publicId>/checks/trigger"`（`Idempotency-Key` 须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` 且不含 `..`）应返回 `503 ORION2_UNCONFIGURED`；在真实 Mega2 后端模式下 `deps` 页面图形占位区显示空（`—`，属预期）。
  4. 点击 **Merge CL** 完成合并（注：拥有对应合并权限的用户可执行；若无权限会在页内提示 403 错误）：
     - 验证 CL 状态变为 `Merged`，`Files` 页不再有待合并变更；
     - 立即打开 `/en/workspace/code/project/...`，无需清缓存即可看到新合入的文件内容，同时终端 `git pull` 可拉取到合入后的 `main` 提交。

### `T-UI-05`（P0）：Issues 议题全流程

- **测试步骤**：
  1. 访问 `/en/workspace/issues`，确认默认选中 `Open` 标签及 `?q=is:open` 查询参数，点击 **New issue** 跳转到独立全宽创建页 `/en/workspace/issues/new`。
  2. 填写 **Title**（必填）、在编辑栏选择 **Status**（`Backlog / Todo / In progress / In review`）；在块编辑器 `RoamComposer` 中输入内容并拖拽/选择一张图片上传（调用 `POST /api/upload`，回插图片地址；注意创建页不带 Write/Preview 标签）。
  3. 在右侧 **Issue properties** 栏依次测试：**Assignees**（指派自己或他人）、**Labels**、**Type**、**Projects**、**Milestone**，展开 **Fields** 确认默认优先级显示 **`Default (P2)`**。
  4. 点击 **Create**（或勾选 `Create more` 连续创建），跳转至 `/en/workspace/issues/<id>`。
  5. 在详情页：发表包含 `@<other_user>` 的评论、点击表情反应（固定支持 `👍 🎉 🚀 ❤️`，再次点击取消）、点击 **Close issue** 后切到 `Closed` 标签确认可见，再点击 **Reopen issue** 恢复为开放态。

### `T-UI-06`（P0）：协同文档（Docs）与 `megaui-collab` 实时协作

- **前置校验**：打开任意文档页查看网页源码确认 `<html data-collab-url=...>` 属性。若本机回环栈中未配置 `MEGA_COLLAB_BROWSER_URL` 且镜像构建时未内联 `NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL`，文档仍可经 REST 2s 自动保存并显示 `Saving…`/`Saved`，但不会建立 WS 实时同步（此时可给 `megaui-next` 补充 `MEGA_COLLAB_BROWSER_URL=ws://127.0.0.1:7002`）。局域网 HTTPS 安装默认已自动配置 `/collab`。
- **测试步骤**：
  1. **创建与标题防重**：在 `/en/workspace/docs` 点击 **New doc** 输入标题 `Integration Doc A` 并 **Create & edit**，自动进入 `/en/workspace/docs/<docId>`；再次尝试用相同标题创建，确认弹窗报错 `409`（`A document with this title already exists.`）。
  2. **兼容重定向校验**：手动访问 `/en/workspace/docs/<docId>/edit`，确认自动重定向回 `/en/workspace/docs/<docId>`（单页原地读写）。
  3. **双浏览器实时协作**：
     - 浏览器 A（用户 A）与无痕浏览器 B（用户 B）同时打开上述文档页。
     - 观察编辑器右上角连接状态从 `Connecting…` 变为 `Live`（局域网 HTTPS 下 DevTools Network 出现 `wss://<host>:8443/collab` 101 连接；本机为 `ws://127.0.0.1:7002/` 101），且顶部 `Editors online` 头像互相可见。
     - 在 A 窗口键入正文与标题（`# Heading 1`），验证 B 窗口约 1 秒内实时同步渲染，TOC 目录同步更新；停止输入等待 >2 秒，在浏览器 DevTools Network 确认 **`POST /api/mega/docs/{id}/save` 返回 `200`**（**注意**：处于 `Live` 实时协作模式时，芯片保持显示 `Live` 而不会变成 `Saved`，仅在非协作纯 REST 模式下才显示 `Saved`），随后刷新 B 确认内容已持久化到 Postgres。
  4. **工具栏、元数据与版本恢复**：
     - 测试行内 **Rename**、加星 **★**、**Share**（复制链接）、**Publish / Return to draft**；
     - 在评论区发表评论（含 `@mention`，注：文档评论不含反应/打字中状态）；
     - 打开右侧 **Versions** 历史版本链接 `?v=<n>`，验证只读横幅并点击 **Restore this version** 确认恢复为新版本。
  5. **双链与链接图谱**：创建文档 B `Integration Doc B` 并使用 `[[Integration Doc A]]` 引用 A；打开 `/en/workspace/docs/graph` 验证存在 `B → A` 连线，打开文档 A 查看 `References / Backlinks` 面板显示文档 B。
  6. **（HTTPS/LAN 必测）协作只读门禁验证**：当开启 `MEGA_COLLAB_AUTHZ_URL`（局域网 HTTPS 默认开启，`MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED=0`）时，说明如何验证只读协作：因产品当前无 UI 接口添加 `viewer` 协作者（所有已登录未配置行的用户默认解析为 `admin` 可写），可先在测试环境直接调用鉴权接口验证，或在 `megaui` 库写入一条 `viewer` 行后再重连 WS：
     ```bash
     # 方式 1：直接向内部鉴权接口验证（填入实际 docId 与用户 B 的 Better Auth userId）
     curl -fsS -X POST http://127.0.0.1:7001/api/internal/collab/access \
       -H "Authorization: Bearer $MEGA_COLLAB_INTERNAL_TOKEN" -H 'content-type: application/json' \
       -d '{"docId":"<docId>","userId":"<userB_id>"}' | jq .
     # 未设 viewer 行前返回 reason:"editor"；向 mega_doc_collaborators 插入 role='viewer' 后再调用返回 reason:"read_only"（封禁用户返回 allow:false）；重连浏览器 B 后确认 B 处于只读状态。
     ```

### `T-UI-07`（P0）：Channels 频道与 DM 私信

- **测试步骤**：
  1. **公开频道**：用户 A 在左侧栏 **Channels → +** 打开 `/en/workspace/channels/new`，创建公开频道 `it-public`，发送包含 `@<userB>` 与 `!` 关联 CL 引用的消息（`Enter` 发送，`Shift+Enter` 换行）。
  2. 用户 B 打开 `#it-public`：在开启 Collab 时 1 秒内收到消息（关闭 Collab 时 ≤15s 轮询收到），测试回复 Thread 线程、添加反应（`👍 🎉 🚀 ❤️`）、编辑自己的消息出现 `(edited)` 标记，并确认用户 B 的 Inbox 收到 `@mention` 通知。
  3. **私有频道权限**：用户 A 创建 `Private` 频道，在未邀请用户 C 前，确认用户 C 无法查看/访问（BFF 返回 403/404）；随后在 **Members → Invite people** 邀请用户 B 加入，再测试 **Remove** / **Leave**。
  4. **DM 私信**：在左侧栏 **Chat → +**（`/en/workspace/dm/new`）选择用户 B，跳转 `/en/workspace/dm/<id>` 互发消息，验证第三方用户不可见且 B 的 Inbox 收到通知。

### `T-UI-08`（P1）：Tags（Releases）、Images（OCI）、Inbox、Sessions 与附件上传

- **Tags / Releases（`/{lang}/workspace/tags`）**：
  - 点击 **Draft release** 创建草稿，确认卡片显示 `DRAFT` 徽章后点击 **Publish**，返回首页验证 `Latest release` 卡片已更新。
  - **关键确认**：这是 MegaUI 本地的 Release 记录，**不会**在 Mega2 仓库中生成 Git Tag（Mega2 Git Tag 见 `T-M2-07`）。
- **Images（`/{lang}/workspace/images`）**：
  - 在完成 `T-M2-09` 推送镜像后打开本页，确认列出对应仓库、Tag 与 `docker pull` 命令（**提示**：本机回环默认未设 `MEGA2_OCI_PUBLIC_URL` 时，macOS 上页面展示容器内地址 `mega2:8000`，宿主机本地拉取请使用 `127.0.0.1:9000`；Linux 显示 `127.0.0.1:9000`，LAN HTTPS 显示 `<host>:9443`）。
- **Inbox（`/{lang}/workspace/inbox`）**：
  - 验证来自 Issue / CL / Doc / Channel `@mention` 与 DM 的未读通知计数，切换 `All / Unread` 过滤，使用快捷回复并在回复后确认相应 CL/Issue 出现新评论，测试单条已读与 **Mark all read**。
- **Sessions（`/{lang}/workspace/sessions/[threadId]`）**：
  - 访问 `/en/workspace/sessions/sess_demo` 验证演示视图可正常打开，访问其他任意 ID 返回 404 `not-found`（**重要**：该页面当前仅为内置 `sess_demo` 演示夹具，**不展示** Mega2 Agent Traces；同时 `/api/mega/agent/**` 未启用返回 404，真实 Agent Traces 通过 Bot API 读取）。
- **Upload（`POST /api/upload`）**：
  - 通过 UI 或 `curl -s -b "$COOKIE_JAR" -F file=@sample.png "$WEB/api/upload?purpose=attachment"` 上传 PNG/JPEG/GIF/WebP/SVG/BMP（附件上限 10 MiB、头像上限 1 MiB），返回 `200` 及 `data.url`（位于 `S3_PUBLIC_URL` 之下）；上传非图片类型或超大文件应分别返回 `415 UPLOAD_INVALID_TYPE` 与 `413 UPLOAD_FILE_TOO_LARGE`。

### `T-UI-09`（P0）：用户设置 8 大分区（`/{lang}/workspace/settings`）

验证侧栏导航准确包含以下 8 个 `?section=` 分区，且 `?section=code-readme` 自动跳转 `/workspace/admin/code-readme`、未知参数回退到 `profile`：

1. **`profile`**：编辑 Display Name（≤60 字符）、上传头像（≤1 MiB）、填写 Bio（≤280 字符）。
   - **重要校验**：Bio 为 `megaui-next` 进程内存存储，服务重启后清空（属预期）；**修改 Display Name 会直接改变该用户在 Mega2 中的主体名**（因此 `tester` 切勿随意改名以免失去 `/project` Cedar 授权）。
   - **飞书模式**：Display Name 为只读并显示 `Synced from Feishu` 提示，头像控件隐藏并显示 `Your profile picture is managed by Feishu`，保存仅提交 Bio。
2. **`account-security`**：显示当前活跃会话数，测试 **Change password** 与 **Sign out others**，确认其它已登录浏览器/会话立即失效跳回登录页（注意：此页不提供注销账号或忘记密码链接，属预期）。
3. **`ssh-keys`（与 Mega2 双向联动）**：添加一条 `ssh-ed25519` 公钥（测试非法类型如 `ssh-dss` 应报 400），验证 `GET /api/v1/user/ssh/list` 同步出现，并可用该私钥成功进行 `T-M2-05` Git SSH 操作；同时测试 GPG 公钥添加与删除。
4. **`tokens`（与 Mega2 PAT 联动）**：选择 `30 days` / `90 days`（默认）/ `1 year` 生成新令牌，确认明文仅在弹窗展示一次、关闭后列表仅展示掩码与到期日；使用该 Token 作为 Git HTTP 密码推送成功，随后点击 **Delete** 撤销，验证下一条 Git 推送立即失败。
5. **`appearance`**：切换 Theme、Density 与 Accent Color，验证写入 `localStorage` 并跨页面即时生效。
6. **`notifications`**：修改全局开关与各事件偏好（`systemRequired` 事件复选框为禁用态）并保存，验证同步到 Mega2 `/api/v1/user/notification/preferences`（**注意**：界面上的投递方式下拉框 `delivery_mode` 当前版本不会发送至 Mega2，刷新后重置为默认值，属已知现状）。
7. **`shortcuts`**：核对只读快捷键参考表（说明：当前版本仅 `⌘K / Ctrl+K` 已接通）。
8. **`bot-grants`**：在系统管理员创建启用状态的 Bot 后（见 `T-UI-10`），点击 **Issue short-lived grant** 挑选作用域（仅展示该 Bot 允许的 `allowedScopes` 子集，如 `docs:write`、`channels:write`、`code:read`）、**允许路径前缀（请加入 `/project` 以便后续测 `bot/v1/code`）** 与整数 TTL（`1..86400` 秒，默认 1800s，非整数或越界会被拒绝），复制一次性 `mgrant_...` 密钥；随后点击 **Revoke**，确认状态变为 `Revoked`。

### `T-UI-10`（P0）：System Admin 控制台与 Bot Delegated API（`/{lang}/workspace/admin/*`）

- **前置条件**：
  - 使用在 `MEGAUI_SYSTEM_ADMIN_EMAILS` 中注册/登录的管理员账号（`MEGAUI_SYSTEM_ADMIN_EMAILS` 在向导中为可选，仅在首次匹配登录/注册时消费一次，之后更改不再生效；会话必须拥有 `system_admin_session` 凭据，仅在 `/admin/users` 把普通用户角色改为管理员**不会**使其当前已登录会话获得管理员权限；普通 `tester` 访问 `/admin` 应返回 HTTP `403` 页且账号菜单无 **System admin** 入口）。
  - 另可验证管理员邀请接口：`POST /api/mega/system-admin/admins/invite` 在默认 `EMAIL_PROVIDER=test` 下返回 `200 {invited:true, ...}` 并写入 `admin.invite.sent` 审计日志；若配置了可收信的 `smtp`（如 Mailpit）或 `resend`，可取出邮件中的激活链接并访问 `/{lang}/system-admin/verify-email?token=...` 完成激活。
- **测试步骤（A. 默认 Legacy 本地认证模式下可完整验证的页面）**：
  1. **`/admin` 概览与 `/admin/code-readme`**：编辑自定义 Markdown 并保存，回到 `/workspace/code` 确认根目录底部展示新 README。
  2. **`/admin/users`（用户管理与封禁联动）**：
     - 搜索用户（`?q=` 匹配姓名/邮箱/ID）；测试角色变更，尝试降级/封禁最后一名管理员应被拦截返回 `409 LAST_SYSTEM_ADMIN`。
     - 封禁一个临时测试用户：确认其既有浏览器会话立即被销毁无法访问，再检查 `/admin/audit` 生成封禁及 **`mega2.user.credentials.revoke_all`** 审计记录（注意观察其实际结果：`success` 表示已连带吊销 Mega2 凭据；若本机未配 `MEGA2_INTERNAL_ADMIN_BEARER` 或通信异常可能记为 `rejected`/`upstream_failed`/`unknown`，此时网站账号仍会被封禁），最后解除封禁。
  3. **`/admin/issues`（议题元数据设置）**：增删 Labels、Types、Milestones、Projects，并将某个 Priority 设为 `isDefault`，回到 `/workspace/issues/new` 验证默认优先级同步变更。
  4. **`/admin/bots` 与 Bot Delegated API（`/api/mega/bot/v1/*`）**：
     - 在 `/admin/bots` 创建一个新 Bot（slug 匹配 `^[a-z0-9][a-z0-9._-]{1,62}$`，勾选 `docs:write`、`channels:write`、`code:read`、`cl:read`、`traces:read`），生成一次性令牌 `mbot_...`（验证单 Bot 最多 2 个有效令牌，第 3 个返回 `BOT_TOKEN_LIMIT_REACHED`）。
     - 在 Settings → `bot-grants` 为该 Bot 签发 `mgrant_...` 短期授权（务必在 Allowed path prefixes 中填入 `/project`）。
     - 执行 Bot API 验证（**无需 Cookie 与 `Origin` 头**）：
       ```bash
       curl -fsS "$WEB/api/mega/bot/v1/whoami" \
         -H "Authorization: Bearer $BOT_TOKEN" \
         -H "X-Mega-Bot-Grant: $BOT_GRANT" | jq .
       # 本地文档写（scope: docs:write；body 须省略或传入序列化的编辑器 JSON，不可传纯文本）
       curl -fsS -X POST "$WEB/api/mega/bot/v1/docs" \
         -H "Authorization: Bearer $BOT_TOKEN" \
         -H "X-Mega-Bot-Grant: $BOT_GRANT" \
         -H 'Content-Type: application/json' -d '{"title":"Bot Integration Doc"}' | jq .
       # 默认 Compose 未配置 MEGA2_BOT_ASSERTION_SECRET 且授权已包含 /project 前缀时，返回 503 BOT_UPSTREAM_UNCONFIGURED（若未配路径前缀会先返回 403 BOT_PATH_DENIED）
       curl -sS "$WEB/api/mega/bot/v1/code/tree?path=/project" \
         -H "Authorization: Bearer $BOT_TOKEN" \
         -H "X-Mega-Bot-Grant: $BOT_GRANT" | jq .
       ```
     - 打开生成的文档，确认侧栏展示 `Last edited by Bot · delegated by <user>`；测试向 DM 发消息返回 `403 BOT_DM_FORBIDDEN`（注：发往普通频道亦须在 Grant 的资源作用域中授权该频道）；撤销 Grant 或停用 Bot 后再次调用返回 `401 BOT_GRANT_INVALID` / `BOT_TOKEN_INVALID`。
  5. **`/admin/audit` 与 `/admin/orion`**：验证审计日志记录所有管理动作（状态必为 `success`、`rejected`、`upstream_failed`、`unknown` 之一）；访问 `/admin/orion`（不带 `?taskId` 时仅显示 `"Orion task"` 标题；`system-admin/orion/*` BFF 在未配 Orion2 时返回 `500 INTERNAL`，而专用 `/api/mega/orion/tasks?cl_link=...` 与 `checks/trigger` 返回 `503 ORION2_UNCONFIGURED`）。
- **测试步骤（B. 需飞书登录门禁的 Mega2 后台管理页面）**：
  - **在默认 Legacy 模式下**访问 `/admin/groups` 与 `/admin/code-admins`，验证页面清晰提示 **`Code administration requires signing in with Feishu.` / `代码管理需要使用飞书登录。`**；直接访问 `/admin/push-queue` 与 `/admin/notifications` 页面时渲染 Next 通用错误页（HTTP `500`），而其 BFF 接口 `GET /api/mega/system-admin/push-queue` 与 `GET /api/mega/system-admin/notification-event-types` 明确返回 **`403 MEGA2_CODE_ADMIN_UNAVAILABLE`**。
  - **在飞书模式下**（配合一名同时在 Mega2 `MEGA_MONOREPO__ADMIN` 中或已 bootstrap 的飞书系统管理员）：
    - **`/admin/groups`（访问控制）**：新建组（验证命名正则 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` 拦截非法名称）；将该组引用到一条仓库规则后尝试删除该组，验证界面保留 Mega2 原始冲突理由 `409 MEGA2_CEDAR_CONFLICT`（`Mega2 refused the access-control change: ...`）；检查未匹配本地用户的 Cedar 主体直接展示原始主体名。
    - **`/admin/code-admins`（代码管理员）**：使用可搜索用户选择器添加/查看管理员；验证对非本地用户显示 **`Not a local user / 非本地用户`**；验证当仅剩 1 名根管理员时删除按钮禁用并提示 **`The last root admin cannot be removed. / 不能移除最后一名根管理员。`**。
    - **`/admin/push-queue` & `/admin/notifications`**：验证页面分别展示 Mega2 推送队列快照 JSON 与通知事件类型开关表。

---

## 6. 阶段 4：跨层集成、降级与运维生命周期测试

### `T-X-01`（P0）：跨界面 Cedar 权限与凭据吊销一致性

- **环境**：已启用 `MEGA_CEDAR__ENFORCEMENT=enforce` 的 `megaui` 栈（局域网 HTTPS 默认开启），非管理员用户拥有唯一写组 `it_writers` 权限（无祖先 `/` 权限），且已准备好该用户的 MegaUI 会话、Mega2 PAT 和已绑定的 SSH 私钥。
- **测试步骤与预期**：
  1. **撤销前**：同一用户分别通过 MegaUI Web/BFF、Git HTTP（PAT）及 Git SSH 向受保护路径写入/推送，三端均成功创建或更新 CL。
  2. **即时撤销**（二选一：经 Cedar Admin API 移除其 `it_writers` 成员；或经 System Admin `/admin/users` 封禁该用户并确认 `/admin/audit` 中 `mega2.user.credentials.revoke_all` 记录为 `success`）：**不重启任何容器**，立即再次测试：
     - 移除 Cedar 写组时：MegaUI BFF 写操作返回 `403`、Git HTTP Push 返回 `403`、Git SSH Push 拒绝；
     - 封禁用户（且 `revoke_all` 为 `success`）时：MegaUI 既有 Cookie 会话在下一请求立即失效跳回 `/signin`，同时 `mega2` 侧令牌/SSH 密钥被吊销，Git HTTP/SSH 认证失败，`/admin/audit` 记入审计（注：若 `revoke_all` 为 `skipped`/`upstream_failed`/`unknown`，MegaUI 仍保持封禁但不可误认为 Mega2 凭据已吊销）。

### `T-X-02`（P1）：Mega2 不可用时的降级与错误边界

- **目的**：验证 Mega2 异常时 MegaUI 的真实错误映射与局部降级能力。
- **测试步骤**：
  1. 停止 `mega2` 容器（使用完整 `COMPOSE_ARGS` 停掉 `mega2`，保持 Postgres 和 `megaui-next` 运行）：
     ```bash
     docker compose "${COMPOSE_ARGS[@]}" stop mega2
     ```
  2. 验证以下各端点与页面：
     - `GET http://127.0.0.1:7001/api/health` → 仍返回 **`200` `healthy`**（`/api/health` 仅探测 Postgres）。
     - 访问 `/en/workspace`（首页）与 `/en/workspace/code` / `/cls`：依赖 Mega2 的读接口在自动重试退避后（最多 5 次尝试、总延迟约数秒）返回 **`500 INTERNAL`**，首页弹出 `MEGA-HOME-LOAD` 告警带 **Retry**（同时 `GET /api/mega/workspace` 接口响应兜底返回站点名），Code 与 CL 页面显示不可用提示而不崩溃；在飞书管理员页界面提示 `Mega2 cannot be reached. Try again later.`（对应 BFF `503 CODE_ADMIN_API_UNAVAILABLE`）。
     - 访问 `/en/workspace/issues`、`/docs`、`/channels/...`、`/tags`、`/inbox`：这些纯 MegaUI 本地库功能应**完全正常读写**。
  3. 恢复 `mega2` 容器：
     ```bash
     docker compose "${COMPOSE_ARGS[@]}" start mega2
     ```
     等待健康后点击页面 Retry 恢复正常（注：只有当 Mega2 自身明确对写请求回复 HTTP `503` 时，MegaUI BFF 才向前端透传 `503 MEGA2_UNAVAILABLE`）。

### `T-X-03`（P1）：局域网 HTTPS 跨端全链路验证

- **前置条件**：按 `T-INST-06` 完成局域网 HTTPS 部署，并从另一台局域网客户端（或宿主机携带 `--cacert`）验证。
- **测试步骤**：
  1. 将 `$SECRETS/ca/ca.crt` 导入客户端操作系统/浏览器受信任根证书（macOS 钥匙串设为始终信任；Linux 放入 `/usr/local/share/ca-certificates/` 并执行 `update-ca-certificates`；Git 配置 `http.sslCAInfo`）。
  2. 在浏览器打开 `https://<host>:8443/en/signin` 完成登录：
     - 打开协作文档确认 DevTools 中 WS 成功连接 `wss://<host>:8443/collab`（101）且 `Live` 生效；若已按 `T-UI-06` 步骤 6 验证过 `viewer` 行或内部鉴权接口，确认只读权限在 `/collab` WSS 上真实生效；
     - 上传一张附件图片（`/api/upload`），确认返回的 URL 以 `https://<host>:10443/mega2/...` 开头且浏览器能直接加载显示（不依赖 macOS 本机 `.orb.local` DNS）；
     - 经 `https://<host>:9443/project` 执行 `git clone` / `push` 并测试 Artifact 预签名下载（经 `10443`）。
  3. 用错误 `Host` 头访问网关返回 `421`；缺失 `Origin` 或使用不匹配的 `Origin` 调 BFF 变更接口均返回 `403 CSRF_ORIGIN_REJECTED`。

### `T-OPS-01`（P0）：重跑向导保留数据卷升级与证书续签

- **测试步骤**：
  1. 在既有数据（已创建 Issue、Doc、CL 或测试文件）的运行实例上，使用**最初传入的相同 Compose 来源参数**再次运行（注意：无参数执行会打开模式选择器并下载官方 Compose，不会自动复用此前指定的本地 Compose 文件）：
     ```bash
     cd /Volumes/Data/mega2
     ./deploy-local.sh ./macos-orbstack-megaui-compose.yml
     ```
  2. 在数据卷提示页保持默认的 **保留现有卷**，应用确认重跑。
- **预期结果**：
  - 所有已有文档、Issue、代码提交及测试账号均完好保留；
  - 若处于外部 HTTPS 模式，剩余有效期不少于 398 天的现有 CA 被自动复用，并重新签发一份新的 397 天服务器叶子证书（用于到期前无损续签）；
  - 提示：修改已初始化完成的管理员邮箱或 Mega2 根管理员配置，不会回溯抹除已固化的既有权限。

### `T-OPS-02`（P1）：访问模式切换（外部 HTTPS ↔ 本机回环）

- **测试步骤**：
  1. 在已部署外部 HTTPS 的项目上重跑 `./deploy-local.sh <compose>`，第 2 步选择 **仅此设备 · 本机回环**，确认应用；
  2. 随后使用 `COMPOSE_ARGS` 检查容器列表和端口监听状态。
- **预期结果**：
  - 向导自动停止并移除**本项目标注**的 Nginx 网关容器（不会误删其他 Compose 项目容器），清理对应网关入口；
  - Web（`7001`）、Collab（`7002`）、Mega2（`9000`）恢复本机回环访问，原数据卷默认保留；注意旧 HTTPS 会话 Cookie 失效需清除站点 Cookie 后重新登录 `http://127.0.0.1:7001`。

### `T-OPS-03`（P0）：`wipe` 安全确认保护与干净卸载

- **测试步骤**：
  1. 触发 `wipe` 安全保护测试：重跑 `./deploy-local.sh <compose>`，在数据卷菜单选择清空数据，先输入非 `wipe` 的任意字符串（如 `yes`），验证确认拒绝并将卷动作重置为保留后退回数据卷菜单；随后再次进入清空流程输入精确小写 `wipe`，进入最终确认页时**默认高亮选项为退出**，直接按回车验证不会误删数据。
  2. 使用已通过 `$DEPLOY_DIR/secrets/$PROJECT/deploy-local.compose.yml` 单独校验构造的 `COMPOSE_ARGS` 执行保留数据卷的清理（`down`；必须显式提供非空 `PROJECT`，切勿回退或叠加基础 Compose 模板；若 `"$SECRETS/deploy-local.compose.yml"` 缺失或项目证据不匹配，立即停止）：
     ```bash
     DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
     : "${PROJECT:?请将 PROJECT 设为 deploy-local.sh 实际选定的项目名}"
     BASE_COMPOSE=/Volumes/Data/mega2/macos-orbstack-megaui-compose.yml   # 按实际栈模板调整
     SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
     test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
       "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     [ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
       "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
     COMPOSE_ARGS=(--project-directory "$(dirname "$BASE_COMPOSE")" -p "$PROJECT" -f "$SECRETS/deploy-local.compose.yml")

     # 保留数据停止：
     docker compose "${COMPOSE_ARGS[@]}" down
     docker compose "${COMPOSE_ARGS[@]}" ps -a
     docker volume ls
     ```
  3. 仅当确认需要彻底清除容器、网关与具名卷（`down -v`）时，执行下列独立且自包含的破坏性清理步骤（会重新校验 `PROJECT`、`$SECRETS/deploy-local.compose.yml` 与 `$SECRETS/.mega2-scope.json`，基于当前校验后的 `PROJECT` 重新构造 `COMPOSE_ARGS`，并要求显式输入 `wipe` 确认；或在向导确认页主动选应用 `wipe`）：
     ```bash
     DEPLOY_DIR="${MEGA2_DEPLOY_DIR:-$HOME/.mega2}"
     : "${PROJECT:?请将 PROJECT 设为 deploy-local.sh 实际选定的项目名}"
     BASE_COMPOSE=/Volumes/Data/mega2/macos-orbstack-megaui-compose.yml   # 按实际栈模板调整
     SECRETS="$DEPLOY_DIR/secrets/$PROJECT"
     test -f "$SECRETS/deploy-local.compose.yml" || { echo "Missing $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     jq -e --arg p "$PROJECT" '[(.services // {})[] | .labels["com.mega2.project"] // null] | (length > 0) and all(. == $p)' \
       "$SECRETS/deploy-local.compose.yml" >/dev/null || { echo "Mismatched project evidence in $SECRETS/deploy-local.compose.yml" >&2; exit 1; }
     [ ! -f "$SECRETS/.mega2-scope.json" ] || jq -e --arg p "$PROJECT" '.project == $p' \
       "$SECRETS/.mega2-scope.json" >/dev/null || { echo "Mismatched project evidence in $SECRETS/.mega2-scope.json" >&2; exit 1; }
     COMPOSE_ARGS=(--project-directory "$(dirname "$BASE_COMPOSE")" -p "$PROJECT" -f "$SECRETS/deploy-local.compose.yml")

     printf '输入 wipe 以确认删除项目 %s 的具名卷: ' "$PROJECT" && read -r confirm && [ "$confirm" = "wipe" ] && {
       docker compose "${COMPOSE_ARGS[@]}" down -v
       docker compose "${COMPOSE_ARGS[@]}" ps -a
       docker volume ls
     }
     ```
- **预期结果**：
  - 输入 `wipe` 必须完全匹配且二次最终确认才会真正销毁容器与 Docker 具名卷。
  - **关键注意**：若使用了 `MEGA2_DATA_DIR` 或自定义宿主机绑定目录，`docker compose down -v` **不会**删除宿主机目录内的文件，需手动按需清理。同样，`external: true` 外部卷不会被 `docker compose down -v` 删除，因此 `wipe` 会以 `UNMANAGED_VOLUME` 拒绝且 `create` 会将其视为既有数据。

---

## 7. 测试验收记录表

### 7.1 环境元信息

| 字段 | 填写内容 |
|---|---|
| 测试日期 / 测试人员 | |
| 宿主机 OS & Docker / OrbStack 版本 | |
| `mega2` 分支/Commit 或镜像 Tag | |
| `megaui` 分支/Commit 或镜像 Tag | |
| 部署组合（`megaui` / `storage-only` · 本机 / 局域网 HTTPS · 本地认证 / 飞书） | |

### 7.2 用例结果登记表

| ID | 优先级 | 用例名称 | 结果 (`PASS`/`FAIL`/`N/A`) | 备注 / 缺陷单 |
|---|---|---|---|---|
| `T-PRE-01` | P0 | `./deploy-local.sh --self-test --strict-engine` 离线单元测试并强制覆盖引擎用例 | | |
| `T-PRE-02` | P0 | `./deploy-local.sh --self-test-gateway` 四栈网关/TLS 校验 | | |
| `T-INST-01` | P0 | 交互式三步向导标准安装（`megaui` + 本机） | | |
| `T-INST-02` | P0 | 容器健康、DB/桶初始化、密钥与日志核对 | | |
| `T-INST-03` | P1 | 本地自建镜像联调（`MEGA2_DEPLOY_PULL_POLICY=missing`） | | |
| `T-INST-04` | P1 | 自定义宿主机数据目录与端口冲突处理 | | |
| `T-INST-05` | P0 | `storage-only` 纯存储模式安装 | | |
| `T-INST-06` | P1 | 局域网 / 外部设备 HTTPS 安装与私有 CA 信任 | | |
| `T-INST-07` | P1 | 飞书企业登录模式安装与向导联动核对 | | |
| `T-M2-01` | P0 | Mega2 健康检查、Status 与 OpenAPI / Swagger UI | | |
| `T-M2-02` | P0 | Git Smart HTTP（`review` 模式推送生成/更新 CL） | | |
| `T-M2-03` | P0 | Git Smart HTTP（`storage-only` 模式直推 `main`） | | |
| `T-M2-04` | P1 | Monorepo 路径策略、Provision 与 ImportRepo | | |
| `T-M2-05` | P0 | Git SSH 协议（`2222` 端口）与写策略校验 | | |
| `T-M2-06` | P1 | Git LFS 大文件上传与克隆验证 | | |
| `T-M2-07` | P0 | HTTP 文件、目录树、API 写入与 Git Tags 接口 | | |
| `T-M2-08` | P0 | Cedar 访问控制与跨请求即时吊销（`enforce`） | | |
| `T-M2-09` | P1 | OCI 容器镜像仓库（`/v2/` 推拉与单层上限） | | |
| `T-M2-10` | P1 | Build Artifacts 产物预签名直传与下载 | | |
| `T-M2-11` | P1 | Agent Traces 默认关闭校验与启用后检索 | | |
| `T-M2-12` | P1 | Libra CLI 联动与既有自动化 Smoke 脚本 | | |
| `T-UI-01` | P0 | MegaUI 认证流程、Fail-Closed 门禁与账号生命周期 | | |
| `T-UI-02` | P0 | Workspace 首页、导航、⌘K 面板与语言/主题 | | |
| `T-UI-03` | P0 | Code 代码浏览、高亮、Markdown 预览与图片路由 | | |
| `T-UI-04` | P0 | Change Lists（CL）端到端评审与合并 | | |
| `T-UI-05` | P0 | Issues 议题创建、属性、评论、反应与开关 | | |
| `T-UI-06` | P0 | 协同文档（Docs）与 `megaui-collab` 实时协作 | | |
| `T-UI-07` | P0 | Channels 公开/私有频道与 DM 私信 | | |
| `T-UI-08` | P1 | Tags（Releases）、Images、Inbox、Sessions 与 Upload | | |
| `T-UI-09` | P0 | 用户设置 8 大分区（含 SSH / PAT / Bot Grants 联动） | | |
| `T-UI-10` | P0 | System Admin 控制台与 Bot Delegated API | | |
| `T-X-01` | P0 | 跨界面 Cedar 权限与凭据吊销一致性 | | |
| `T-X-02` | P1 | Mega2 不可用时的降级与错误边界（500 / 局部可用 / 503） | | |
| `T-X-03` | P1 | 局域网 HTTPS 跨端全链路验证 | | |
| `T-OPS-01` | P0 | 重跑向导保留数据卷升级与证书续签 | | |
| `T-OPS-02` | P1 | 访问模式切换（外部 HTTPS ↔ 本机回环） | | |
| `T-OPS-03` | P0 | `wipe` 二次确认保护与环境清理 | | |

---

## 8. 常见故障排查

| 现象 | 常见原因 | 排查与解决方法 |
|---|---|---|
| **访问 Artifact 预签名 URL / RustFS 返回 502** | macOS 系统代理（如 Clash 等）劫持了本机回环或 `.orb.local` 流量 | 先执行 `env \| grep -i proxy`，尝试使用 `curl --noproxy '*'` 对比；在代理软件中显式将 `127.0.0.1`、`*.orb.local` 加入直连规则 |
| **Artifact 下载报签名错误（SignatureDoesNotMatch）** | 手动替换了预签名 URL 中的 Host（如把 `mega2-rustfs.orb.local:9000` 改成 `127.0.0.1:9000`） | Host 参与 SigV4 签名计算，严禁修改。macOS 确认 OrbStack 正常运行并可解析 `mega2-rustfs.orb.local`；跨设备访问请启用局域网 HTTPS 模式（走 `10443` 代理） |
| **文档一直显示 `Connecting…` 或无 `Live` 实时同步** | ① 回环模式下镜像构建未内联 `NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL` 且未设置 `MEGA_COLLAB_BROWSER_URL`；② HTTPS 下 `MEGA_COLLAB_BROWSER_URL` 误配成 `ws://` 触发 Mixed Content | 查看网页源码 `<html data-collab-url=...>` 属性；本机可显式注入 `MEGA_COLLAB_BROWSER_URL=ws://127.0.0.1:7002`，HTTPS 必须为 `/collab`；另检查 `curl -fsS http://127.0.0.1:7002/health` |
| **局域网登录失败或所有保存操作报 `403 CSRF_ORIGIN_REJECTED` / Nginx `421`** | 浏览器实际访问的地址（协议/主机/端口）与 `APP_BASE_URL` / `BETTER_AUTH_URL` / Nginx `server_name` 不一致 | 严格使用安装结束时打印的精确地址（如安装选了域名，不能用 IP 访问，反之亦然）；确认客户端已信任 `~/.mega2/secrets/<project>/ca/ca.crt` |
| **已登录 Cookie 仍报 `401` 或 API 跳回登录页** | 浏览器插件或上游反代附加了 `Authorization` / `Proxy-Authorization` / `x-api-key` 头（`resolveWebActor` 会拒绝非人类认证头并视作未登录） | 在反代中剥离非人类认证头或排查浏览器插件 |
| **用户改名后无法向 `/project` 推代码报 `403`** | MegaUI 按 Better Auth **Name** 映射到 Mega2 主体；在 Settings → Profile 修改 Display Name 改变了用户名，导致 `tester` 的 Cedar 授权不匹配 | 保持 Name 与 Cedar 授权用户名一致（或更新 Cedar 规则） |
| **后台点击 Access control / Code Admins 提示需要飞书登录，或 Push Queue 报错** | 默认 `deploy-local.sh` 安装使用 `legacy` 本地认证；Mega2 代码管理后台（`requireSystemCodeAdmin`）强校验飞书会话 | 属预期保护行为；需在 `AUTH_MODE=enterprise` + `AUTH_PROVIDER=feishu` 环境下测试这些页面 |
| **`website-db-init` 启动失败导致 `megaui-collab` / `megaui-next` 阻塞超时** | Postgres 异常或跨库混用了 `mega2` 数据库 | 查看日志 `docker logs <website-db-init-container>`；确保 `DATABASE_URL` 指向独立的 `megaui` 库而非 `mega2` 库 |
| **本地重新构建镜像后行为未变化** | 三个 MegaUI 镜像 Tag 不一致，或 `pull_policy: always` 重新拉取了远程 `latest` | 确认 `megaui`、`megaui-db-init`、`megaui-collab` 使用同一自定义 Tag，并以 `MEGA2_DEPLOY_PULL_POLICY=missing` 或 `never` 启动 |
| **重跑向导提示 test account 密码校验失败并跳过更新** | 保留了旧数据库卷，且本次配置的 `MEGA2_TEST_PASSWORD` 与卷内已存账号密码不一致 | 使用首次生成的 `~/.mega2/secrets/<project>/test-account.json` 中的旧密码，或清空卷后重装 |
| **仓库集成测试（`cargo test`）中 LFS 用例版本报错** | 仓库级 `integration_git_lfs` 测试严格对齐宿主机与 `git-cli` 容器版本（当前钉住 `git-lfs/3.8.1`） | 普通冒烟只需任意可用 `git-lfs`；跑仓库级 `cargo test` 请按 [`../development.md`](../development.md#git-lfs-版本与钉住版本不一致) 统一版本 |
| **测试过程中查看详细安装与运行日志** | 需要定位安装卡点或容器内部异常 | 安装日志：`~/.mega2/logs/deploy-local-*.log`；容器日志：`docker compose "${COMPOSE_ARGS[@]}" logs -f mega2 megaui-next megaui-collab` |
### 只读白名单检查（DL-16）

从源码树运行写集内适配器：

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_cli --dry-run --json'
```

预览不发送请求。`./deploy-local.sh test --mode=read-only --dry-run --json` 仍被未改动的 `app.py` / `sh_00_base.sh` 分发器拒绝。

| 检查 | 期望 |
|---|---|
| `GET /api/v1/status` | HTTP 200，正文为 `http ready` |
| `GET /api/openapi.json` | HTTP 200，且含 `paths` 对象 |
| Git v2 | 恰好一次能力广告，不含 ref 行，并带有最终 flush |
| `mega_refs` / `mega_ref_tombstones` | 行数与摘要不变，包括第一次 Git 请求时发生的写入 |
| 用户身份 | `access_token` 与 `ssh_keys` 上的用户名保持不变 |
| Traces | traces 关闭时为 `SKIP(traces-disabled)`；否则一次带授权的 `GET /api/v1/traces/capabilities` |
| 方法 | 不出现 `DELETE`、`POST`、`PUT` 或 `PATCH` |

`/api/v1/health` 不是健康路由。`/api/v1/repos`、`/api/v1/users`、`/api/v1/refs` 与 `/api/v1/tombstones` 下列表路由没有注册。
### 作用域过滤快照检查（DL-127）

共享实例可以新增不含 `dltest-` 的行。这些行使 `ignored` 增加，只读运行仍然通过。新增或缺失的 `dltest-` 行使运行失败。人类可读汇总与 JSON 汇总都报告 `ignored`，失败的运行也保留该计数。

检查会读取快照的每一页。丢失 `items` 字段属于无法判定的失败，而不是空列表。

### 默认部署后钩子检查（DL-56）

健康的向导部署完成后，成功摘要以翻译对 `本机访问` / `On this device` 开始。该调用只运行一次部署后钩子。确认矩阵已经运行，失败返回非零，并且容器和数据卷保持原样。

| 开关 | 期望 |
|---|---|
| 默认 | 成功摘要开始后运行一次只读检查 |
| `MEGA2_POST_DEPLOY_TEST=off` | 零次探测，跳过状态写入已有清单 |
| `SKIP_POST_TEST=1` | 零次探测，跳过状态写入已有清单 |
| 已 source 的 `dl_run_post_deploy_after_health --skip-post-test` | 零次探测，并记录跳过 |
| `./deploy-local.sh --skip-post-test` | 被未改动的公开分发器拒绝 |

事件是 NDJSON v1 记录，含 `schema_version` 1，以及 `event` 为 `test.result` 或 `test.summary`。写回使用 `sync_manifest_durable` 和 `load_manifest`。空目录不会变成清单。父目录同步失败会留下 `.manifest-sync-pending` 和 `MANIFEST_DIR_SYNC_PENDING`。失败的 `os.replace` 仍是 `OSError`，不会留下该标记。

### 外部 TLS 网关检查（DL-30）

提供明确的外部目标。计划省略这些字段时，只读运行器从有效部署状态补上网关主机、Web 端口、对象端口、CA 路径和 SNI。当前 `default.conf` 会独立地从 Compose 挂载的 `/etc/nginx/conf.d/default.conf` 或 `targets.gateway_config` 解析。

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_external_probe 127.0.0.1 8443 /path/to/ca.crt --sni gw.example.test --host-header gw.example.test --web-port 8443 --object-port 10443'
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_external_probe 127.0.0.1 10443 /path/to/ca.crt --mode storage-only --sni gw.example.test --host-header gw.example.test --object-port 10443'
```

| 检查 | 期望 |
|---|---|
| 无 `ca_file` | 系统信任握手成功 |
| 有 `ca_file` | 所给 CA 握手成功 |
| 私有 CA 负向对照 | 系统信任根以 `certificate-verify-failed` 拒绝私有 CA；公信 `ca_file` 仍可能被接受 |
| SAN | 未列入的主机名以主机名不匹配拒绝 |
| 错误 Host | 已验证会话返回 `421` |
| Web `/api/health` | 握手已验证；`/` 可以返回 `302` |
| Web `/api/internal` | `megaui` 下为 `404`；`storage-only` 下为 `SKIP(storage-only-no-web)` |
| 对象 `/_mega_gateway_health` | 对象端口返回 `200` |
| Host 透传 | 报告的 `upstream_host` 与发出的头一致，或当前配置中对象 location 设置了 `proxy_set_header Host $http_host;` |
| 明文 | 客户端状态为 `400`；报告的上游计数为 `0`；缺少计数表示证据不可用，而不是已验证的零 |
| `access=local` | 每个外部行都是 `SKIP(access-local)` |

上面的命令必须先 source。子进程 `./deploy-local.sh` 不能把该函数装进父 shell。Nginx 把 `497` 映射为 `400`。

### 可逆写入检查（DL-17）

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible --dry-run --json'
```

公开的 `./deploy-local.sh test --mode=reversible-write` 在 DL-128 之前保持关闭，错误码为 `REVERSIBLE_WRITE_NOT_YET_ENABLED`，退出码为 78。再加上 `--dry-run` 或 `--json` 时，错误码为 `UNKNOWN_ARGUMENT`，退出码为 2，因为 `app.py` 不在本卡写集内。已 source 的适配器打印六类矩阵且不发送请求。六类中的两类（SSH 与 GPG）延后。公开 CLI 的在线执行保持关闭。

| 形态 | 认证 | 资源 | 决定 |
|---|---|---|---|
| `megaui` | Bearer | 标签 | 运行 |
| `megaui` | 无 | 标签、Webhook、OCI 上传 | `SKIP(auth-required)` |
| `megaui` | cookie | 访问令牌 | 运行 |
| `megaui` | 仅 Bearer | 访问令牌 | `SKIP(session-required)` |
| `megaui` | 任意 | SSH / GPG | `SKIP(ssh-disabled)`、`SKIP(gpg-disabled)` 或 `SKIP(deferred-dl-128)` |
| `storage-only` | 任意 | Webhook | `SKIP(storage-only-no-webhook)` |
| `storage-only` | cookie | 访问令牌 | 仅当 OCI、用户令牌和 `website_api_base_url` 都具备时运行，否则 `SKIP(storage-only-no-user-tokens)` |
| `storage-only` | 任意 | SSH / GPG | 功能启用时为 `SKIP(storage-only-no-ssh)` / `SKIP(storage-only-no-gpg)` |
| 任意 | `oci` 关闭 | OCI 上传 | `SKIP(oci-disabled)` |

| 资源 | 创建 | 删除 | 定位符 | 删除状态 | 认证 |
|---|---|---|---|---|---|
| 标签 | `POST /api/v1/tags` | `DELETE /api/v1/tags/{name}` | 标签名 | 200 | Bearer |
| 访问令牌 | `POST /api/v1/user/token/generate` | `DELETE /api/v1/user/token/{key_id}` | 数值 id | 200 | cookie |
| SSH 密钥 | `POST /api/v1/user/ssh` | `DELETE /api/v1/user/ssh/{key_id}` | 数值 id | 200 | cookie，延后 |
| GPG 密钥 | `POST /api/v1/gpg/add` | `DELETE /api/v1/gpg/remove` | `key_id` | 200 | cookie，延后 |
| Webhook | `POST /api/v1/webhooks`（`active: false`，没有 `name`） | `DELETE /api/v1/webhooks/{id}` | 数值 id | 200 | Bearer |
| OCI 上传 | `POST /v2/{repo}/blobs/uploads/` | `DELETE /v2/{repo}/blobs/uploads/{uuid}` | UUID | 204 | Bearer |

令牌列表按 Mega2 掩码匹配，而不是原始密钥。常量 `******` 和未包装的列表会被拒绝。意图日志是项目目录中的 `test-intents.ndjson`，目录模式 `0700`，文件模式 `0600`，并在创建前写入唯一的 `dltest-` 标记。失败的 `CommonResult` 不能授权删除。

### 独立缺失与信号清理检查（DL-57）

`--keep-test-data` 留存标记仍由 DL-128 负责。本卡不开放公开的可逆写入 CLI。在已 source 的可逆运行之后，或用写集内 runner 配合记录替身，确认下列各项。

| 检查 | 期望 |
|---|---|
| `gpg_key` SQL | 只读 `SELECT count(*)`，按 `gpg_key.rs` 的 `user_id`、`key_id` 和 `fingerprint` 过滤 |
| `oci_upload` SQL | 只读 `SELECT count(*)`，按 `oci_upload.rs` 的 `uuid` 和 `repo_name` 过滤 |
| 身份 | 期望的库名、实例和主机独立于 `reader.identity()`；读取器不与自身比较 |
| 删前可见性 | 同一实例在删除前能看到目标行；否则结果不是 `VERIFIED_ABSENT` |
| 缺凭据、查询失败、错库、同名异实例或异宿主 | `UNVERIFIED_MANUAL_CHECK` |
| 标签 / 令牌 / SSH / Webhook 列表 | 精确定位符匹配；标签页发送 `path=/`；游标终止；`MAX_PROBE_PAGES = 100` |
| 非 2xx、失败的 `req_result`、畸形定位符、截断满页、解码错误 | 拒绝；不得当作缺失 |
| 报告 | 只有 `VERIFIED_ABSENT`、`SKIP` 和 `UNVERIFIED_MANUAL_CHECK`；每个可操作资产一行；残留是单独的失败 |
| `SIGINT` | `dl_test_reversible` 从 `DL_TEST_INTENT_ROOT` 或解析后的状态目录启用清理；待处理的 `dltest-` 资产通过真实契约删除器删除；第二次运行是空操作 |
| `404` 与 `500` | 只有 HTTP 状态 `404` 算作已经缺失；名称含 `404` 但状态为 `500` 的资产保持未解决 |
| `--keep-test-data` | 记录留存边界；强制执行仍属 DL-128 |

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible --dry-run --json'
```

公开的 `./deploy-local.sh test --mode=reversible-write` 路径保持关闭。

### 缺失与信号清理（DL-57）

非 2xx 的列表页被拒绝。`SKIP` 是报告状态，不是已验证的删除。缺少凭据、查询失败、错库，以及同名不同主机，都保持 `UNVERIFIED_MANUAL_CHECK`。标签列表请求包含 `path=/`。`SIGINT` 清理是幂等的，并把 HTTP 404 视为已经不存在。公开执行仍属于 DL-128。

### 可逆写入适配器（DL-128）

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible --dry-run --json'
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible --config plan.json --json'
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_reversible_keep_data --config plan.json --json'
```

公开的 `./deploy-local.sh test --mode=reversible-write` 仍返回 `REVERSIBLE_WRITE_NOT_YET_ENABLED`。已 source 的适配器按指纹删除 SSH 密钥，并按 `key_id` 删除 GPG 密钥。`--keep-test-data` 不会报告零残留通过。只读探针通过 `database.name`、`database.instance_id` 或 `database.host`，以及 `database.readonly_dsn` 配置。reader 观察当前库名和服务器地址。`database.instance_id` 必须等于该地址；地址为空时等于库名。错库、同名不同主机、查询失败和缺少凭据都保持 `UNVERIFIED_MANUAL_CHECK`。`run-context.json` 不保存 bearer token。运行中的信号保留 `kept: true` 资产；显式 `--signal-cleanup` 再删除它们。

### 全量一次性适配器（DL-18）

```bash
bash -c 'source scripts/deploy_local/sh_40_ops.sh; dl_test_disposable --dry-run --json'
```

公开的 `./deploy-local.sh test --mode=full-disposable` 仍返回 `UNKNOWN_SUBCOMMAND`。已 source 的适配器 dry-run 不创建任何东西。非 dry-run 只删除本次分配的子目录，失败的 `compose up` 仍会拆除，并在销毁之后比较生产文件和外部行。栈接入 `MEGA_DATABASE__DB_URL`、`MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID`、Redis、`dltest` 桶，以及 mega2 在 8000 端口上的 `service http`。评审、OCI 和 schema 用例必须观察到真实操作。残留包括遗留容器和卷。`INT` 和 `TERM` 会转发给 runner。
