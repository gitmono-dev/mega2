# Mega2 快速开始

[English](quick-start.md) · 中文

Mega 是第一代 Monorepo 平台；mega2 是面向 Agent 的第二代引擎，核心能力是 Monorepo 与 Agent Traces 归档。推荐将 mega2 与 ScorpioFS（把仓库挂载到 Agent 的本地文件系统）和 Libra（Agent 版本控制与工作流工具）配合使用。本快速开始聚焦 Monorepo 的 Git 快速上手与首次推送；Traces 轨迹归档及进阶场景（LFS、OCI、构建产物、仓库迁移等）见[进阶使用场景](./recipes.zh.md)与[使用指南](./user-guide.zh.md)。

从 gitmega.ai 下载适用于当前平台的 Compose 文件（不需要克隆 mega2 源码仓库），启动本地 mega2 评估栈：macOS + OrbStack 使用 [`macos-orbstack-storage-only-compose.yml`](../macos-orbstack-storage-only-compose.yml)，Linux 使用 [`linux-storage-only-compose.yml`](../linux-storage-only-compose.yml)。本指南会带你通过 HTTP 克隆仓库、推送到 `main`，再用 API 读回结果；后续示例还涵盖仓库迁移、Git LFS、OCI 镜像、构建产物和数据持久化。该栈从 **Docker Hub 拉取正式发布镜像**（`genedna/mega2:latest`），不从源码构建，也不需要单独执行初始化命令或提供 token。分支与 Tag 规则见[使用指南](./user-guide.zh.md)。

## 前置条件

- **macOS：**需要 OrbStack；macOS 版 Compose 文件依赖 `*.orb.local` DNS。
- **Linux：**需要 Docker Engine；Linux 版 Compose 文件让 mega2 使用 host networking。
- **两者都需要：**Docker Compose v2、`git` 和 `curl`。不需要 mega2 源码仓库的检出：把 compose 文件下载到你选定的工作目录（例如先运行 `mkdir mega2-eval && cd mega2-eval`），下文的 `docker compose` 命令都在该目录运行。
- 首次 `up` 会拉取 `genedna/mega2:latest`、PostgreSQL、Redis、RustFS 与 RustFS CLI 镜像，耗时取决于网络。

## 启动栈

以下命令只用于全新具名卷试用栈。若要绑定宿主目录，请从[持久化步骤](#将数据保存到宿主机目录)开始。若已有数据，先执行[停栈、重建和升级](#停栈重建和升级)中的检查。

```bash
case "$(uname -s)" in
  Darwin) COMPOSE=macos-orbstack-storage-only-compose.yml ;;
  Linux) COMPOSE=linux-storage-only-compose.yml ;;
  *) echo "此示例仅支持 macOS OrbStack 和 Linux Docker" >&2; unset COMPOSE; false ;;
esac &&
  curl -fsSLO "https://gitmega.ai/$COMPOSE" &&
  docker compose -f "$COMPOSE" up -d --wait
```

下载的文件就是本仓库根目录的同名文件，只引用镜像和具名卷，不依赖仓库中的其它文件。两个文件都固定了 Compose 项目名（Linux 为 `mega2-linux`，macOS 为 `mega2-macos`），容器和具名卷不随所在目录变化。

旧版 macOS 栈可能以目录名作为项目名。用 `docker compose ls -a` 核实原名，保留数据时每次传入 `-p <旧项目名>`。固定容器名 `mega2-rustfs` 和端口 9000 不能供两个项目同时使用。

全新试用栈首次启动时，`rustfs-init` 创建 `mega2` 桶，应用自动初始化空 Monorepo。用 `curl -fsS http://127.0.0.1:9000/readyz` 检查就绪。

> **仅供本机使用：**该栈将 `push_auth` 设为 `none`，Git clone、fetch 和 push 均无需凭据，因此 9000 端口只绑定到 `127.0.0.1`。不要将其改为 `0.0.0.0`，也不要通过反向代理对外暴露。共享网络或公网部署应配置 token 鉴权，详见[部署指南](./deployment.zh.md)。

## 克隆、推送并验证

### 1. HTTP clone 子路径

在 storage-only 模式下，应克隆仓库子路径；不支持直接克隆根路径 `/`。

```bash
git clone http://127.0.0.1:9000/project
cd project
```

### 2. 推送 main

monorepo 公开分支只有 `main`。匿名设置下推送不需要凭据：

```bash
echo "# hello mega2" > hello.md
git add hello.md && git commit -m "add hello.md"
git push origin main
```

Monorepo 路径只能推送到 `main`，其它分支以及 Git 客户端发起的 Tag 推送都会被拒绝（`/third-party` 下的 ImportRepo 不受此限，见下文「迁移现有 Git 仓库」）。请通过 HTTP API 或 Libra 命令 `libra mega2 browser` 创建、查看和删除 Tag；完整操作规则见[使用指南](./user-guide.zh.md)。

### 3. API 读回与 Swagger UI

```bash
# 读回刚推送的文件内容，应输出 hello.md 的内容
curl -fsS "http://127.0.0.1:9000/api/v1/blob?path=/project/hello.md"
```

在 Swagger UI 中查看 HTTP API，包括 Git Smart HTTP、LFS、产品写入、Tag 和 OCI `/v2`：`http://127.0.0.1:9000/swagger-ui`。OpenAPI 文档位于 `/api/openapi.json`。独立运行的 storage-only 服务端不含内置 Web UI；如需基础终端目录浏览与 Tag 操作，请在 Libra 工作副本中运行 `libra mega2 browser`，如需完整浏览器工作区，请使用开源的 [MegaUI](https://github.com/gitmono-dev/megaui) 全栈 Compose（`macos-orbstack-megaui-compose.yml` 或 `linux-megaui-compose.yml`）。Git clone、fetch、push 仍使用 Git 客户端。

## 示例：在新路径建仓库

用 `git init` 新建的仓库不能直接推送到尚不存在的 Monorepo 路径（`/third-party` 之外）：服务端会以 `MONO_PATH_UNINITIALIZED` 拒绝并提示先开通。开通只创建目录，可重复执行；开通后 clone 该路径，在其上提交并推送。允许的根、三类首推情形与错误码见使用指南的[「Monorepo 路径策略与首次使用」](./user-guide.zh.md#25-monorepo-路径策略与首次使用)。

```bash
# 在 mega2 容器内开通 /project/demo（本评估栈无需 token）；容器内端口随 compose 文件而定
case "$COMPOSE" in macos-*) PORT=8000 ;; *) PORT=9000 ;; esac
docker compose -f $COMPOSE exec mega2 mega2 path provision --server http://127.0.0.1:$PORT /project/demo

# clone 开通好的路径，提交并推送
git clone http://127.0.0.1:9000/project/demo
cd demo
echo "# demo" > README.md
git add README.md && git commit -m "add README.md"
git push origin main
```

`mega2 path provision` 需要 0.39.4 及以上的镜像。旧栈请先按[升级步骤](#停栈重建和升级)处理。开通成功时输出 `created /project/demo (<commit>)`，重复执行输出 `already exists /project/demo`。本机装有 mega2 CLI 时，也可以直接运行 `mega2 path provision --server http://127.0.0.1:9000 /project/demo`；需要 token 的部署通过环境变量 `MEGA2_TOKEN` 传入 token。

## 示例：推送嵌套目录

**无需预先创建目录。**在 `/project` 的克隆中直接建立多级目录并推送，`rust-lang/` 和 `rust-lang/crate/` 会随本次 push 一并写入：

```bash
git clone http://127.0.0.1:9000/project
cd project
mkdir -p rust-lang/crate
echo "# crate" > rust-lang/crate/README.md
git add . && git commit -m "add rust-lang/crate"
git push origin main
```

推送后，这个嵌套路径就是一个可独立 clone / push 的子路径，也可以直接经 API 读回：

```bash
# 读回嵌套路径下的文件
curl -fsS "http://127.0.0.1:9000/api/v1/blob?path=/project/rust-lang/crate/README.md"

# 子路径克隆（不要对根 / 做根 clone）
git clone http://127.0.0.1:9000/project/rust-lang/crate
```

## 示例：迁移现有 Git 仓库

如需迁入已有仓库并保留分支和 Tag，请将它放在 `/third-party` 下的 **ImportRepo** 路径中。该路径遵循常规 Git 语义，允许多个分支和由 Git 客户端管理的 Tag。目标路径不存在时，push 会自动创建仓库，无需预先设置：

```bash
cd /path/to/your-repo
git remote add mega2 http://127.0.0.1:9000/third-party/your-repo
git push mega2 --all     # 推送全部分支
git push mega2 --tags    # 推送全部 tag
```

之后照常 clone / fetch：

```bash
git clone http://127.0.0.1:9000/third-party/your-repo
```

ImportRepo 可以持续更新，新的提交与 Tag 再推送一次即可：

```bash
cd /path/to/your-repo
echo "next" >> CHANGELOG.md
git add CHANGELOG.md && git commit -m "next change"
git tag -a v1.1 -m "v1.1"
git push mega2 --all
git push mega2 --tags
```

`--all` 与 `--tags` 只推送本地已有的分支与 Tag。推送被拒时（通常 Git 客户端先以 `fetch first` 拒绝；服务端广告之后才被其它推送改动的 ref 以 `IMPORT_REPO_STALE_REF` 拒绝），先 `git fetch mega2`，合并或变基后再推送；Tag 冲突需要单独处理。

要让 ImportRepo 跟随上游的全部分支与 Tag，改用下文 brewfs 示例的 `--mirror` 克隆，之后每次同步运行 `git fetch --prune origin && git push --mirror mega2`。`--mirror` 会让 ImportRepo 与镜像克隆完全一致：上游没有的分支与 Tag（例如上面直接推到 mega2 的 `v1.1`）会被删除或强制覆盖。仓库使用 Git LFS 时，每次同步依次运行 `git fetch --prune origin`、`git lfs fetch --all origin`、`git lfs push --all mega2` 与 `git push --mirror mega2`，把 LFS 对象也传到 mega2。上游缺少部分 LFS 对象时（如 brewfs），`git lfs fetch` 以非零退出是预期情况，不要因此中止：像 brewfs 示例那样设置 `git config lfs.allowincompletepush true` 后继续执行后两步。

不再需要时可以清理。本评估栈是 `push_auth=none`，HTTP 清理端点对合法请求一律回 403，请回到 compose 文件所在目录，在 mega2 容器内运行运维 CLI（`-e MEGA_LOG__PRINT_STD=false` 让 stdout 只剩结局行）：

```bash
docker compose -f $COMPOSE exec -T -e MEGA_LOG__PRINT_STD=false mega2 mega2 import-repo remove --path /third-party/your-repo --yes
```

再次推送需要 0.40.2 及以上的镜像，`mega2 import-repo remove` 需要 0.40.11 及以上。旧栈请先按[升级步骤](#停栈重建和升级)处理。成功时输出 `removed /third-party/your-repo (repo_id=<n>, cleanup_id=<n>)` 并以 0 退出；之后该路径的 clone 回 404，再次推送会导入为一个新仓库。输出 `pending …`（退出码 3）时，按 stderr 的提示用 `--cleanup-id` 续做。在 `exec -T` 下按 Ctrl-C 只会结束 compose 客户端，容器内的清理会继续运行，不要立即重跑。其它结局与退出码、保留策略，以及需要 token 的 HTTP 清理，见使用指南的[「ImportRepo 生命周期」](./user-guide.zh.md#26-importrepo-生命周期)。

两种路径语义不要混淆：

- `/third-party/**`（ImportRepo）：多分支、客户端 tag 合法，可以持续推送更新，也可以清理——适合托管第三方依赖源码、迁入已有仓库。
- 其它路径（Monorepo）：公开分支只有 `main`，Git 客户端不能推送 Tag。已有仓库的多分支历史不能直接推入 Monorepo 子路径；详见[使用指南](./user-guide.zh.md)。

## 示例：镜像 GitHub 仓库（brewfs）

下面以 <https://github.com/brewfs/brewfs> 为例，演示如何通过一次 push 镜像已有 GitHub 仓库的全部分支和 Tag：

```bash
git clone --mirror https://github.com/brewfs/brewfs.git
cd brewfs.git
git lfs fetch --all origin                # 尽力而为；有一个历史对象在 GitHub 上已 404
git config lfs.allowincompletepush true   # 推送仍可用的 LFS 对象
git remote add mega2 http://127.0.0.1:9000/third-party/brewfs
git push --mirror mega2
```

两点说明：

- `--mirror` 会推送**所有** ref，包括全部分支和 Tag。相比之下，前一示例中的 `git push mega2 --all` 只推送本地分支；普通克隆通常只有 `main`。
- brewfs 使用 Git LFS 存储大型测试文件。其历史中引用的一个对象已从 GitHub 删除，因此 `git lfs fetch --all` 会报告 404，这是预期情况。将 `lfs.allowincompletepush` 设为 `true` 后，仍可推送当前可用的 LFS 对象。

验证带注释 Tag 和 LFS 文件都已完整往返：

```bash
git clone http://127.0.0.1:9000/third-party/brewfs /tmp/verify-brewfs
cd /tmp/verify-brewfs
git for-each-ref refs/tags                       # v0.0.1 / v0.1.1 / v0.1.2
git cat-file -t v0.1.2^{tag}                     # => tag（annotated tag 对象完好）
ls -la tests/scripts/xfstests-prebuilt/xfstests-prebuilt.tar.gz
# 约 8 MB 的 gzip——从 mega2 的 LFS 对象存储取回的是真实字节，不是指针
```

## 示例：使用 Git LFS 管理大文件

该栈在 `/info/lfs` 提供标准 Git LFS 协议，可直接使用常规 `git-lfs` 客户端。LFS 写入与 Git push 共用 `git.push_auth`；本评估栈允许匿名写入。请先在宿主机安装 `git-lfs`，并用 `git lfs version` 确认可用。

```bash
git clone http://127.0.0.1:9000/project
cd project
git lfs install --local                       # 每个克隆执行一次
mkdir -p lfs-demo && cd lfs-demo
git lfs track "*.bin"                         # 写入 .gitattributes
head -c 2097152 /dev/urandom > big.bin        # 一个 2 MiB 二进制
git add .gitattributes big.bin
git commit -m "add LFS-tracked big.bin"
git push origin main                          # 先执行 "Uploading LFS objects: 100% (1/1)"
```

Git 提交中保存的是 LFS 指针；实际的 2 MiB 文件内容会在 push 时上传到对象存储。再克隆该子路径，确认检出时取回的是原始文件：

```bash
git clone http://127.0.0.1:9000/project/lfs-demo /tmp/verify-lfs
cmp lfs-demo/big.bin /tmp/verify-lfs/big.bin && echo identical
```

LFS 对象和 Git blob 共用对象存储（本栈使用 RustFS），因此下文关于数据卷和持久化的说明同样适用。

## 示例：用 OCI 仓库托管容器镜像

该栈在同一端口的 `/v2` 路径提供 OCI Distribution 仓库，Compose 文件通过 `MEGA_OCI__ENABLED=true` 启用。OCI 仓库要求 storage-only 模式，本栈已通过 `MEGA_GIT__PUSH_AUTH` 配置满足此条件。任何 OCI 客户端都可连接；Docker 默认将 `127.0.0.1` 视为不安全仓库，因此本机评估可直接使用 HTTP：

```bash
docker pull alpine:3.21
docker tag alpine:3.21 127.0.0.1:9000/project/alpine:quickstart
docker push 127.0.0.1:9000/project/alpine:quickstart

# 回读验证：删掉本地 tag，从 mega2 拉取
docker rmi 127.0.0.1:9000/project/alpine:quickstart alpine:3.21
docker pull 127.0.0.1:9000/project/alpine:quickstart
docker run --rm 127.0.0.1:9000/project/alpine:quickstart cat /etc/alpine-release

# 或直接查询仓库 API
curl -s http://127.0.0.1:9000/v2/project/alpine/tags/list
```

仓库写入与 Git push 共用 `git.push_auth`；本评估栈允许匿名写入。Blob 和 manifest 都存放在 RustFS 对象存储中。若要从其它机器访问，请配置 TLS，或将仓库主机添加到相应 Docker 客户端的 `insecure-registries` 列表。

## 示例：用预签名 URL 上传和下载构建产物

将编译产物、发布包等文件作为 **Artifact Set** 存放在 `/api/v1/repos/{repo}/artifacts` 下。流程分为 discovery、batch、commit 三个请求。mega2 负责处理元数据并签发一小时后过期的 S3 预签名 URL；客户端通过该 URL 直接向对象存储（本例使用 RustFS）传输文件，不经过 mega2 中转。

```bash
REPO=project   # 单个 URL 路径段；名字里有 "/" 时用 %2F
BASE=http://127.0.0.1:9000/api/v1/repos/$REPO/artifacts

# 0. Discovery：协议版本、限额、支持的传输方式
curl -s $BASE/discovery

# 1. 准备两个发布文件；每个对象 id 是客户端生成的 UUID
head -c 1048576 /dev/urandom > app-1.0.0.tar.gz
shasum -a 256 app-1.0.0.tar.gz > SHA256SUMS
OID1=$(uuidgen | tr 'A-Z' 'a-z'); OID2=$(uuidgen | tr 'A-Z' 'a-z')

# 2. Batch：登记对象清单，为每个对象拿到预签名 PUT URL
curl -s -X POST -H 'Content-Type: application/json' $BASE/batch --data @- <<EOF
{"namespace": "releases", "object_type": "snapshot", "intent": "upload",
 "objects": [
   {"path": "app-1.0.0.tar.gz", "oid": "$OID1", "size": $(wc -c < app-1.0.0.tar.gz | tr -d ' '), "content_type": "application/gzip"},
   {"path": "SHA256SUMS", "oid": "$OID2", "size": $(wc -c < SHA256SUMS | tr -d ' '), "content_type": "text/plain"}],
 "metadata": {"run_id": "quickstart-demo"}}
EOF
# → {"transfer":"basic","objects":[{"oid":"...","exists":false,
#    "actions":{"upload":{"href":"http://<rustfs>/...?X-Amz-Signature=...",
#    "header":{"Content-Type":"..."},"expires_at":"..."}}}], ...}

# 3. 直接将文件上传到对象存储，不经过 mega2。
#    使用 actions.upload.header 返回的请求头：
curl -X PUT -H 'Content-Type: application/gzip' --data-binary @app-1.0.0.tar.gz "<OID1 的 href>"
curl -X PUT -H 'Content-Type: text/plain' --data-binary @SHA256SUMS "<OID2 的 href>"

# 4. Commit：把已上传的对象登记为一个 Artifact Set
curl -s -X POST -H 'Content-Type: application/json' $BASE/commit --data @- <<EOF
{"namespace": "releases", "object_type": "snapshot",
 "files": [
   {"path": "app-1.0.0.tar.gz", "oid": "$OID1", "size": $(wc -c < app-1.0.0.tar.gz | tr -d ' ')},
   {"path": "SHA256SUMS", "oid": "$OID2", "size": $(wc -c < SHA256SUMS | tr -d ' ')}],
 "metadata": {"run_id": "quickstart-demo"}}
EOF
# → {"artifact_set_id":"...","status":"ok","missing_objects":[]}
```

确认 `status` 为 `ok` 且 `missing_objects` 为空。只要有一个对象在存储中找不到，这次 commit 就整体不提交：响应为 `status: "missing_objects"`，并列出缺失的 oid；补传这些对象后重新 commit。要读回文件，请使用预签名下载 URL；`curl -L` 会跟随重定向并连接到 RustFS：

```bash
# 列出集合 / 把文件解析为对象 id
curl -s "$BASE/sets?namespace=releases&object_type=snapshot"
curl -s "$BASE/resolve-file?namespace=releases&object_type=snapshot&path=app-1.0.0.tar.gz"

# 下载：302 跳转到预签名 GET，或返回 JSON 链接（?mode=link）
curl -L -o dl.tar.gz "$BASE/objects/$OID1"
cmp app-1.0.0.tar.gz dl.tar.gz && echo identical
curl -s "$BASE/objects/$OID2?mode=link"
```

产物写入与 `git.push_auth` 共用同一道闸门（本栈为匿名）。`object_type` 词汇表（`snapshot`、`provenance`、`run` 等）与协商限额都由 discovery 响应公布。

## 查看日志、停止和清理

普通具名卷试用栈用 `docker compose -f "$COMPOSE" logs -f mega2` 查看日志。若使用下方覆盖文件，所有命令均需带上它。保留原项目名、项目目录、环境变量和全部 `-f` 文件及顺序。仅重启应用时先确认数据库身份、Redis 实例及代号不变，高水位完整，再用 `stop mega2` 和 `up -d --no-deps mega2` 并核验就绪。

具名卷同样需要保留 PostgreSQL 登记的服务端地址和端口。拆除网络前先按下节核对，若不能保证重建时沿用原地址，请停下并保留现有网络和数据库容器。`down` 会移除容器，即使卷保留，重建 Redis 也会改变 `run_id`。停栈前先执行下方的停写和审计步骤。**切勿对需要保留数据的栈执行 `down -v`**。只在确认归属且所有数据都可以丢弃的独立试用项目中删除卷。

## 将数据保存到宿主机目录

以下示例使用 Bash 和当前的纯存储模板。将 `COMPOSE` 设为所选模板文件名，在模板目录中保存 `mega2-compose.persist.yml`。先确认镜像和模板匹配，固定 `MEGA2_IMAGE` 的发布摘要。PostgreSQL 有 120 秒初始化宽限期。应用、属主迁移和割接使用同一个数据目录。

**先固定 PostgreSQL 的容器地址。** 即使宿主端口不变，重建网络时动态 IP 也可能变化，导致已登记的元数据存储身份校验失败。新栈先确认示例网段 `172.30.239.0/24` 与宿主路由、VPN 和 Docker 网络不重叠，确认 `172.30.239.10` 未被占用。若冲突，请在首次启动前同时调整 `subnet`、动态分配范围 `ip_range` 与范围外的固定地址 `ipv4_address`，并保存该配置。

已有库请在拆除原网络前核对并记录原有子网和数据库地址。在应用使用的 schema 中只读查询 `SELECT server_address, server_port FROM mst2_metadata_namespace WHERE singleton = 1`（适用于已登记的库），并与实际 PostgreSQL 连接的服务端地址及端口比对。重建时复用原地址和端口，不能直接套用新栈的示例值。无法确认或复用时停止迁移，不要修改登记记录或强行割接。

```yaml
# mega2-compose.persist.yml
services:
  postgres:
    networks:
      default:
        ipv4_address: 172.30.239.10
    healthcheck:
      start_period: 120s
    volumes:
      - ./mega2-data/postgres:/var/lib/postgresql
  redis:
    volumes:
      - ./mega2-data/redis:/data
  rustfs:
    volumes:
      - ./mega2-data/rustfs:/data
  mega2:
    volumes:
      - ./mega2-data/mega2:/var/lib/mega2
  mega2-data-migrate:
    volumes:
      - ./mega2-data/mega2:/var/lib/mega2
  mega2-snowflake-cutover:
    volumes:
      - ./mega2-data/mega2:/var/lib/mega2
networks:
  default:
    ipam:
      config:
        - subnet: 172.30.239.0/24
          ip_range: 172.30.239.128/25
```

### 全新目录和既有数据

仅对**全新空栈**在私有目录中创建以下目录。如果已存在或命令失败，请停下核查。

```bash
mkdir -m 700 ./mega2-data &&
  mkdir -m 700 ./mega2-data/{postgres,redis,rustfs,mega2}
```

在未启用用户映射的 Linux Docker 上，先为这些新建空目录设置属主。请先核对镜像中的 UID 和 GID。以下示例对应 `postgres:18.7-alpine3.24` 的 `postgres` 用户和 `redis:8.10.1-alpine3.23` 的 `redis` 用户。PostgreSQL 18 在挂载根目录下的子目录初始化，降权后仍须能进入挂载根目录。Redis 入口脚本也会检查数据目录权限。

```bash
sudo chown 70:70 ./mega2-data/postgres
sudo chown 999:1000 ./mega2-data/redis
sudo chown 10001:10001 ./mega2-data/{mega2,rustfs}
```

使用宿主文件共享或用户映射时，按实际映射给各容器用户授权并验证目录访问和读写权限。请勿将这些目录提交到仓库。

已有数据须先停写、审计和备份。切换到绑定挂载不会自动复制旧卷。离线迁移四类数据并保留权限和密钥，确认路径和属主后再启动。`mega2-data-migrate` 只处理 mega2 目录中 UID 为 0 的条目，保留其他属主。不要递归改写所有文件。保留 `core_key.json` 的摘要和 `0600` 权限。

### 首次启动

仅对已证明无发号历史的新库使用默认割接。下列命令逐条执行，任何失败都要停止。先启动依赖，核对桶并迁移属主。

```bash
dc=(docker compose -f "$COMPOSE" -f mega2-compose.persist.yml)
export MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true
"${dc[@]}" up -d --wait --wait-timeout 180 postgres redis rustfs rustfs-init
"${dc[@]}" exec -T rustfs-init /usr/bin/rc ls local/mega2
"${dc[@]}" run --rm --no-deps -T mega2-data-migrate
```

```bash
"${dc[@]}" --profile upgrade run --rm --no-deps -T mega2-snowflake-cutover
```

按下方「核验和启动」继续。空表、空目录或全新 Redis 都不能单独证明没有历史。

### 停栈、重建和升级

先按[发号与恢复流程](./deployment.zh.md#snowflake-发号进程)停掉整个域的写入和发号进程，禁止自动重启，逐库排空。核对域、数据库身份、Redis 逻辑库、`run_id` 和持久化状态，备份并验证可恢复性。审计所有历史签发，含未提交、已删除、回拨前和其他共享库的记录。**没有可信毫秒上界就禁止恢复**。不得用当前时间或现有最大 ID 猜测。

- **`down` 后再 `up`**。仅在完成上述准备后停栈。重建时沿用同一项目和目录。仅执行「首次启动」中的依赖启动和属主迁移命令，核对挂载、备份、数据及新 `run_id`，再执行有界恢复。不要直接启动应用。
- **Redis 重启或换代**。即使 AOF 完整，只要 `run_id` 改变，原代也不能继续签发。保持停写，复查历史和上界，按有界恢复流程换代。
- **旧库升级**。先按 [Linux](./deployment.zh.md#linux-卷迁移与割接) 或 [OrbStack](./deployment.zh.md#orbstack-卷迁移与割接) 步骤核对端点和卷。若旧 Redis 只有 RDB，先按 [Redis AOF](./deployment.zh.md#redis-aof) 在原实例在线设置 `appendfsync always`、`maxmemory-policy noeviction` 并执行 `CONFIG SET appendonly yes`。等待重写完成。在 `INFO persistence` 确认 `aof_enabled=1`、无正在执行或待执行的重写、最后重写和写入状态均为 `ok`，核对清单、键数、哨兵和备份后再切换。启动依赖并迁移属主后，从旧分配器升级必须使用有界恢复。仅健康同代且历史完整的例行更新可用普通确认重验。

### 有界恢复

将审计上界填入 `THROUGH_MS`。确认 PostgreSQL、Redis、宿主机和应用时钟均已越过上界，在首库仅执行一次下列命令。保持所有签发者停止。

```bash
"${dc[@]}" --profile upgrade run --rm --no-deps -T mega2-snowflake-cutover service migrate --confirm-snowflake-cutover --recover-snowflake-through "$THROUGH_MS"
```

同域其余数据库必须已纳入同一审计。仅当 Redis 实例、`run_id`、逻辑库和代号均未改变，本代尚未领取过首个租约、全部槽无租约且高水位仍等于该上界、尚未重新发号时，分别选择对应数据库配置，沿用原上界，在命令末尾追加 `--join-snowflake-generation "$GENERATION"`。`GENERATION` 取首库回执中的 `snowflake_generation`。状态不符时停止并重新审计。

### 核验和启动

核对每库回执中的 `snowflake_db_id`、`snowflake_generation`、Redis 的 `v2` 标记、代号与当前 `run_id`。全部一致后再启动应用。

```bash
"${dc[@]}" up -d --no-deps mega2
(
  start=$SECONDS
  while (( SECONDS - start < 174 )); do
    code=$(curl -fsS --max-time 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:9000/readyz) || code=000
    if [ "$code" = 200 ]; then echo "$code"; exit 0; fi
    sleep 1
  done
  exit 1
)
```

在 180 秒内确认请求成功且状态码为 200。恢复后读回旧对象并逐字节核对。失败时保持停写，保留卷和备份。

## 区分评估栈与测试栈

仓库还提供另外两份 Compose 文件，**用途都是测试和开发**，不能直接替代本评估栈：

- [`docker/docker-compose-storage-only.yml`](../docker/docker-compose-storage-only.yml)（及 `docker/docker-compose-storage-only.auth-none.yml` 覆盖）：从源码**构建**镜像的 trunk 测试栈，使用 token 鉴权，并需先运行 `service init`；适合部署演练和 smoke 测试。用法见[部署指南](./deployment.zh.md)和[`deploy-trunk.md`](./deploy-trunk.md)第 8 节。
- [`docker/docker-compose.test.yml`](../docker/docker-compose.test.yml)：集成测试（IT）数据面，见 [`development.md`](./development.md)。

## 下一步

- 日常使用（clone / push / API / tag / LFS）：[`user-guide.zh.md`](./user-guide.zh.md)
- 配置键、Profile、SecretRef、热加载：[`configuration.zh.md`](./configuration.zh.md)；带注释的样例见 `config/config.toml`
- 部署与运维（token 管理、形态不变式、OCI、Traces）：[`deployment.zh.md`](./deployment.zh.md)、[`deploy-trunk.md`](./deploy-trunk.md)
- 本地开发与测试：[`development.md`](./development.md)
