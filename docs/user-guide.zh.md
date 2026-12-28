# Mega2 使用指南

[English](user-guide.md) · 中文

mega2 是面向 Agent 的第二代 Mega 引擎，主要提供 Monorepo 引擎与 Agent Traces 归档。推荐的 Agent 工作流会将 mega2 与 ScorpioFS（本地文件系统挂载）和 Libra（版本控制工作流）配合使用。本指南介绍日常 Git、HTTP API、大文件、可选服务和 CLI 操作；部署步骤见[部署指南](./deployment.zh.md)，配置键以带注释的 [`config.toml`](../config/config.toml) 为准，错误类型与状态码见[错误模型](./errors.md)。

> **范围：**本指南面向 mega2 默认独立运行的 **trunk / storage-only** 模式，该模式不含内置 Web UI 或 Change List（CL）。终端目录浏览与 Tag 操作可使用 Libra 的 `libra mega2 browser`（见第 6 节）；如需浏览器代码浏览、Change List、Issue、实时协作文档、聊天和 Agent 会话，可将 mega2 运行在 `review` 模式并配合开源的 [MegaUI](https://github.com/gitmono-dev/megaui) 工作区（见 `*-megaui-compose.yml`）。

## 1. 产品形态与边界

仓库行为取决于你使用的路径：

- **Monorepo 路径**（根路径及 `import_dir` 之外的路径）只公开 `main` 分支。Git 客户端推送其它分支或 Tag 都会被拒绝。请通过 HTTP API（见第 4.2 节）或 Libra 命令 `libra mega2 browser`（见第 6 节）创建、查看和删除 Tag。
- **ImportRepo 路径**位于 `[monorepo].import_dir`（默认 `/third-party`）下，遵循常规 Git 语义，允许多个分支和 Git 客户端 Tag 操作，可以持续推送更新，也可以清理（见第 2.6 节）。迁移或托管第三方仓库时可使用这类路径。
- 旧 ImportRepo 中的 `refs/libra/traces` 不在普通代码引用列表中，也不作为代码 `HEAD`；只有该旧引用的仓库呈现 unborn 代码 `HEAD`。
  - **受污染引用。**若某个代码引用的祖先混入旧 traces 提交，普通读取隔离该引用，其余干净引用仍可发现；显式请求受污染提交返回 409 `trace_history_in_code`。有代码推送权限的维护者可通过 receive-pack 显式删除或重置污染引用；receive 广告只向通过推送权限检查者显示该引用，标准 Git 客户端无法从广告取得隐藏旧 traces ref 的更新旧值。
  - **普通 clone/fetch。**普通代码 clone/fetch 的 PACK 按当前授权代码视图中的请求闭包生成，并处理合法 have 以及实际协商的浅取/过滤选项；traces-only 对象不会因同库存放而搭载输出，与代码共用的内容仍可属于合法闭包。对象和 Tag 的精确边界见 [traces 协议](./refactoring/traces.md#6-普通代码-clone-与旧-git-traces)。
  - **读取预算。**旧视图的代码引用或 Tag、提交与授权对象超过已公布预算时返回 413 `response_budget`；读预算超时或数据库读取失败返回 503 `query_timeout`。没有旧 traces 引用的 ImportRepo 在普通代码广告中使用限量引用读取替代原读取，fetch 校验会新增一次引用读取；引用达到 4098 个时可能再按名探测并回退为完整读取。相关读取视图限时 10 秒；读超时或数据库读取失败返回 503 `query_timeout`，receive 广告的数据库读取失败也返回 503。
  - **数据完整性。**缺失祖先或非提交分支顶点按 409 `object_integrity` 整仓拒绝，修复数据后重试。
- 随仓库提供的 storage-only 服务不提供 Web UI，也不包含 Change List（CL）。其 OpenAPI 文档不包含 CL、issue、reviewer 和 user 路由。
- Monorepo 路径上的 Git push 与产品 API 写入共用写入队列和路径 tip 权威；存活 ImportRepo 内部的编辑保存直接写该仓库，见第 4.1 节。写入流程见[架构设计](./architecture.zh.md)。

## 2. Git 客户端操作

### 2.1 Smart HTTP:clone / fetch / push

Git Smart HTTP（`info/refs`、`git-upload-pack`、`git-receive-pack`）挂载在仓库路径下，支持克隆子路径。本地 Compose 栈的端口见 [`deploy-trunk.md`](./deploy-trunk.md) 第 8 节：

```bash
git clone http://127.0.0.1:9000/project
git fetch && git reset --hard origin/main   # trunk 推送后的客户端对齐动作
```

trunk 模式下的推送规则（Monorepo 路径；ImportRepo 见第 2.6 节）：

- 只推送到 `refs/heads/main`；Monorepo 路径上其它分支和 Git 客户端 Tag 写入都会被拒绝。
- 单 commit 推送会原样写入。包含多个 commit 的推送会由服务端 squash 成一个 commit 写入 `main`。推送后运行 `git fetch && git reset --hard origin/main` 与远端对齐，否则下次 push 可能因 non-fast-forward 被拒绝。
- 推送到仓库子路径；storage-only 模式不支持从根路径 `/` 推送。

协议兼容性与 smoke 矩阵见 [`refactoring/protocol.md`](./refactoring/protocol.md)。

### 2.2 SSH:普通代码只读与 Traces 准入

storage-only 的**普通代码仓库不开放 SSH receive-pack**（`git.ssh_receive_pack=false` 仍是强制配置，省略会拒绝启动）；普通代码 SSH 用于 clone / fetch / pull。启用 traces 后，只有通过凭据绑定、owner 与项目写权限检查的 TraceRepo 才有受限的 SSH 命令准入例外，见第 5.3 节；该例外支持 scoped traces 的 SSH PACK 上传和 fetch。普通代码的 `anonymous_access` 与 `push_auth` 认证形态见 [`deploy-trunk.md`](./deploy-trunk.md) 第 4 节。

SSH 公钥认证会检查请求声明的算法与实际签名算法一致；例如声明 `rsa-sha2-512` 却提交 SHA-1 签名的请求会被拒绝，匹配的 RSA-SHA2-512 认证保持支持。现有标准 OpenSSH 密钥的保存、重载和公钥指纹接口保持不变。本次依赖更新没有启用 SSH agent 服务或转发；安全修复来源与密钥兼容说明见[协议文档](./refactoring/protocol.md#ssh-dependency-security)。

### 2.3 推送鉴权:token 或 none

普通代码写面（Git receive-pack、LFS 批/锁写、产品 API 写）共用 `git.push_auth`：

- `token`:HTTP Basic 只取 password(= token 密文),忽略 username;`paths` 前缀按组件边界授权。
- `none`:无凭据写,仅限受控网络(回环 / Unix socket / 内网前置);ImportRepo 的 HTTP 清理端点例外,`none` 时对合法请求一律回 403(见第 2.6 节)。

`[[git.push_tokens]]` 配置、凭据注入方式与风险提示见 [`deploy-trunk.md`](./deploy-trunk.md) 第 3 节；本文不复制 token 值。Traces 另行检查真实凭据、principal binding 和目标授权，`push_auth=none` 不会取消这些检查。

### 2.4 对象格式

`[monorepo].object_format` 默认 `sha1`(标准 Git)。`sha256` 与 `blake3` 是 **git-internal / Libra 扩展**,不宣称与标准 Git 客户端互通,需配合 Libra 使用;口径见 [`refactoring/protocol.md`](./refactoring/protocol.md) 与 [`refactoring/config.md`](./refactoring/config.md)。

### 2.5 Monorepo 路径策略与首次使用

本节是「在 Monorepo 中建一个新路径」的唯一权威说明；快速开始、README 与初始化手册都链接到这里。

**允许的根。**`[monorepo].root_dirs` 列出的一级目录（取值见 [`config/config.toml`](../config/config.toml)，形状规则见[配置指南](./configuration.zh.md)）是「创建」白名单：新路径只能建在某个根之下；`.view`、`.filter` 是按大小写精确匹配的保留名，不能用作一级目录。`import_dir`（默认 `/third-party`）之下的路径是 ImportRepo（见第 1 节），由 Git 推送直接创建，不适用本节，其更新与清理见第 2.6 节。新增一级根要改配置并重启服务；此后该根还不在根树中，只有在已有历史之上新增 commit 的推送能创建它——开通与产品写都不在 `/` 落地。

**第一次推送到新路径。**目标路径已经存在时（已被推送、开通或 API 写入过），按第 2.1 节的规则推送即可。目标路径尚不存在时，trunk 模式按下表处理；表中两种路径策略拒绝在原样重试时保持不变：

| 情形 | 结果 | 下一步 |
|---|---|---|
| 路径不在任何允许的根之下 | 拒绝，`MONO_PATH_NOT_ALLOWED`，列出允许的根 | 改用某个根之下的路径；需要新根时见上文「允许的根」 |
| 路径在允许的根之下，推送的历史从零开始（例如 `git init` 后的第一个 commit），或把另一路径的历史原样推过来 | 拒绝，`MONO_PATH_UNINITIALIZED`，点名开通命令 | 按下文开通路径，clone 后在其上提交，再推送；尚不在根树中的新根见上文「允许的根」 |
| 路径在允许的根之下，推送在服务端已有的 commit 之上至少新增一个 commit（例如 clone 另一个路径后提交） | 接受，按创建语义落地 | 推送后运行 `git fetch && git reset --hard origin/main` 对齐 |

第二、三种情形下新路径不广告任何 ref，Git 会把整段源历史一起发送：其中的 commit 超过 `[monorepo].max_push_commits`（默认 250）时推送以该上限被拒（不带路径策略码，原样重试时文本可能不同）。此时对已有的根改用开通；初始化后新增的根无法开通，可 clone 一个历史较短的路径，在其上提交后推送到新根。

**开通路径。**开通只创建目录（写入一个 `.gitkeep` commit），可重复执行：

- CLI：`mega2 path provision --server <URL> <PATH>`。只读取环境变量 `MEGA2_TOKEN` 作为 push token（`push_auth=none` 时可省略），不读配置文件；成功输出 `created <path> (<commit>)` 或 `already exists <path>` 并以 0 退出，服务端拒绝时把错误文本写到 stderr 并以 1 退出。
- HTTP：`POST /api/v1/path/provision`，请求体 `{"path": "<PATH>"}`；鉴权、状态码与响应形态见运行时 OpenAPI（第 4.4 节）与契约页 [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md)。

开通之后 `git clone <URL><PATH>`，在其上提交并推送。第 4.1 节的产品写在已位于根树中的允许根之下本身就会创建路径，不需要先开通。

**错误码。**路径策略错误的文本以稳定的码开头，客户端可按冒号前的码分支；完整文本格式、HTTP 状态与各码的出现场景见[错误模型](./errors.md)。四个码与对应动作：

- `MONO_PATH_NOT_ALLOWED`：改用允许的根之下的路径（开通，以及没有存活 ImportRepo 处的产品写，对 `import_dir` 之下的路径也返回此码）。
- `MONO_PATH_UNINITIALIZED`：先开通该路径。
- `MONO_PATH_INVALID`：改用规范路径（绝对路径，不含 `.` / `..`、重复或末尾的 `/`）；首段为 `.view` 或 `.filter` 的路径也得到此码，路径开通、产品写与 trunk 下创建该路径的推送均会拒绝。
- `MONO_PATH_CONFLICT`：路径上的某一级已是文件，换一个路径（只由开通返回，API 与 CLI 均然）。

### 2.6 ImportRepo 生命周期

本节是 ImportRepo 更新、清理与保留策略的权威说明，运维 CLI `mega2 import-repo remove` 的用法也以本节为准。ImportRepo 位于 `[monorepo].import_dir`（默认 `/third-party`）之下，`import_dir` 如何划分路径见[初始化手册](./manual/monorepo-init.zh.md)。

**创建与后续推送。**推送到 `import_dir` 之下尚不存在的路径会创建 ImportRepo，并把它挂载到 Monorepo 根树中；路径必须严格位于 `import_dir` 之下：推送到 `import_dir` 本身时服务端以 400 `IMPORT_REPO_PATH_INVALID` 拒绝，Git 客户端只显示 `The requested URL returned error: 400`。此后它是一个可以持续更新的普通 Git 仓库：分支与 Tag 的新建、更新、删除，以及 `--force` 的非快进更新都会被接受。后续推送只更新 ref，不在 Monorepo 根树上产生新 commit，因此第 2.1 节的 squash 与 `git fetch && git reset --hard origin/main` 对齐步骤不适用于 ImportRepo。

**并发与失败粒度。**推送中每个 ref 的更新都以服务端广告时的值为前提：广告之后其它推送或 API 写先改动了该 ref 时，本次对它的更新以 `IMPORT_REPO_STALE_REF` 拒绝（更常见的是 Git 客户端在发送前就以 `fetch first` 拒绝）：先从该 ImportRepo 取得最新 ref（例如 `git fetch mega2`），合并或变基后再推送，有意覆盖时使用 `--force`；Tag 冲突需要单独处理。产品 API 的 `edit/save` 直接写默认分支、不做这一校验，可能覆盖同时发生的推送（第 4.1 节）。同一次推送中，Tag 逐个写入、各自成败；全部分支作为一个批次写入，批次失败时每个分支都报告同一个原因，没有分支前进。推送报告总以 `unpack ok` 开头；服务端不支持 `git push --atomic`。各错误码的完整文本、HTTP 状态与出现场景见[错误模型](./errors.md)的「ImportRepoError」一节。

**嵌套 ImportRepo。**先推送父路径、再推送其下的子路径是可以的，之后父仓库仍可更新（父仓库是升级前挂载、没有挂载来源记录的存量仓库时除外，见下文「兼容性」）；反过来，已有子仓库时再推送父路径，其分支会以 `IMPORT_REPO_PATH_OCCUPIED` 拒绝。清理时须先清理子仓库，否则以 `IMPORT_REPO_HAS_CHILDREN` 拒绝。

**清理。**清理把 ImportRepo 从服务中摘除：删除仓库记录与 ref，从 Monorepo 根树中移除属于该仓库的挂载点（产生一个 `Remove ImportRepo <P>` 根 commit；不属于它的挂载内容保持不动，见下文「兼容性」），随后分批清扫该仓库的 commit、tree、blob 与 tag 元数据。摘除之后，该路径的 clone / fetch 回 404。

**进行中的推送。**摘除提交时仍在进行中的推送，此后要写的 ref 以 `IMPORT_REPO_REMOVED` 拒绝，其中的分支不会落地（Tag 逐个写入，摘除之前已写入的 Tag 属于旧仓库，随清理一并删除）；摘除之后才开始的推送——即使清扫尚未完成——会把该路径导入为一个新的仓库。

**Trace target。**同一次摘除事务还会把路径和 backing import repository 都匹配的 active trace target 停用，并把 binding generation 记成比原来大 1 的值。同路径上的新 ImportRepo 使用新的 target UUID。续做更早的清理不会改动这个新 target。导入目录上的产品 create、delete、move 仍返回 409，也不创建 target。

清理有两个入口，使用同一套清理机制：

- HTTP `POST /api/v1/import-repo/remove`（第 4.6 节）：要求 `git.push_auth = "token"`，且 token 覆盖该路径（第 2.3 节）；`push_auth = "none"` 的部署对合法的清理请求一律回 403（请求体或路径不合法时先回 400 / 422）。请求字段、结局（`removed` / `pending` / `absent`）、续做协议与错误码见契约页 [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md) 的「ImportRepo 叶子清理」。
- 运维 CLI `mega2 import-repo remove`：在服务器上以服务自己的配置运行，适用于 `push_auth = "none"` 等无法使用 HTTP 清理的部署；能读取服务配置及其中的数据库凭据，即是授权。

两个入口的 `absent` 都表示该路径已没有未完成的清理，CLI 的 `removed` 同样如此（运行结束前会排空该路径其余的清理）；HTTP 的 `removed` 只保证本次请求所指的清理已完成，同一路径更早的未完成清理可能仍在，由后续请求继续（见契约页）。

**运维 CLI。**在 Compose 栈中进入 mega2 容器运行（镜像已设置 `MEGA_CONFIG`；`-f` / `-p` 与启动该栈时相同）。裸机部署时使用与服务相同的配置文件、`--profile` / `MEGA_PROFILE` 与 `MEGA_*` 环境变量（例如经环境变量注入的数据库地址），且 `--config` 必须放在 `import-repo` 之前：

```bash
docker compose -f <compose 文件> [-p <项目名>] exec -T -e MEGA_LOG__PRINT_STD=false mega2 mega2 import-repo remove --path /third-party/<repo> --yes
mega2 --config /etc/mega2/config.toml import-repo remove --path /third-party/<repo> --yes
```

- 前提：需要 0.40.11 及以上；服务正在运行（中断遗留的写入队列行由服务回收）；使用与服务相同的镜像或二进制——二进制与数据库 schema 不一致时拒绝执行，命令从不迁移数据库。只接受 storage-only 部署（`git.push_auth` 为 `token` 或 `none`）。配置必须经 `--config` 或 `MEGA_CONFIG` 点名，不会生成默认配置。本次运行的 `redis.url` 与 S3 凭据必须是字面值（`vault://` 引用会被拒绝，可用 `MEGA_REDIS__URL`、`MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID` 与 `MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY` 覆盖）；命令不打开 vault。与服务并行执行前，列出在用的固定编号，为每个 `import-repo remove` 任务选择一个不同且未占用的 `48..=63` 编号，只在本次命令环境中设置 `MEGA_ID_GENERATOR_WORKER_ID`。固定编号仍须通过 Redis 独占，留空字符串、非法值、冲突或 Redis 不可用时拒绝启动。完全未设置时使用动态池 `0..=47`，池满即失败，不回退到哈希。缺少 `--yes` 时不执行任何操作。 清理和审计写入前会验证[数据库准入](deployment.zh.md#snowflake-发号进程)。割接标记、代号或租约检查失败时不会开始删除。
- 输出：stdout 的最后一行是结局行，路径中的控制字符会被转义；日志打到 stdout 时（`MEGA_LOG__PRINT_STD=true`），此前各行是日志。退出码 1 与 2 时不输出结局行，原因写在 stderr；退出码 3 与 130 时 stdout 有结局行，stderr 给出说明。
- Ctrl-C：下表的 130 适用于在前台直接运行 CLI 的情形。在 `docker compose exec -T` 下按 Ctrl-C 只会结束 compose 客户端（它以 130 退出、没有结局行），容器内的命令会继续运行到结束：不要立即重跑，按下文确认它已结束后再查询台账。

| 结局行 / 情形 | 退出码 | 含义与下一步 |
|---|---|---|
| `removed <P> (repo_id=R, cleanup_id=C)` | 0 | 已摘除并清扫完毕。路径上没有存活仓库、只剩未完成的清理时，R 与 C 可能指向更早被摘除的仓库 |
| `absent <P>` | 0 | 这个路径上既没有存活仓库，也没有未完成的清理。`--path` 按原样精确匹配存储的仓库路径，不会去掉 `.git`（Git URL 会），也不纠正拼写：执行前请用下文「查询台账」的 `psql` 形式查询 `SELECT id, repo_path FROM git_repo WHERE repo_path = '<P>'`，确认路径与仓库 id |
| `pending <P> (repo_id=R, cleanup_id=C)` | 3 | 已摘除，清扫未完成（达到 `--max-rounds`，默认 1000 轮，或摘除之后失败）；用 `--cleanup-id C` 续做 |
| `interrupted <P> (repo_id=R, cleanup_id=C)` | 130 | 被 Ctrl-C 中断，摘除已提交；用 `--cleanup-id C` 续做 |
| `interrupted <P>` | 130 | 被 Ctrl-C 中断且没有记录清理，仓库不变，重跑同一命令；stderr 说明台账无法读取时见下文 |
| stderr 给出错误（例如 `<CODE>: …`、`import-repo remove: …`、`Other error: …`、`Database error: …`） | 1 | 本次没有记录清理：按错误码处理（例如 `IMPORT_REPO_HAS_CHILDREN` 须先清理子仓库），或修正前提后重跑；台账无法读取时见下文 |
| 缺少 `--yes` 等用法错误 | 2 | 未执行任何操作 |

- 续做：`--cleanup-id <C>`（配合同一个 `--path`）只继续清扫台账中的这一行，从不摘除存活的仓库，即使该路径已被重新推送也是安全的；不带 `--cleanup-id` 重跑，则会摘除当时存活的仓库（包括期间重新导入的仓库）。主清理完成之后，运行还会按台账清扫该路径其余未完成的清理（`--cleanup-id` 时可能包括更新的行），期间同样不摘除任何仓库；以 `pending` 结束时，其余的行可能尚未处理。
- 台账无法读取：失败或中断之后，CLI 读取清理台账来给出续做句柄；stderr 说明台账无法读取时（退出码 1，或 130 且结局行不带 id），摘除可能已经提交，先按下一条查台账，再决定续做或重跑。
- 查询台账：进程收到 `SIGTERM`（立即以 143 退出，不保证打印续跑句柄）、被 `SIGHUP` 或 `SIGKILL` 终止、崩溃，或在 `exec -T` 下按了 Ctrl-C 时，先确认命令已结束（Compose 栈可用 `docker compose -f <compose 文件> [-p <项目名>] top mega2` 查看容器内是否还有 `mega2 import-repo remove`），再查询该路径的清理台账（评估栈的库用户与库名都是 `mega2`，其它部署使用服务配置中的数据库）：

  ```bash
  docker compose -f <compose 文件> [-p <项目名>] exec -T postgres psql -U mega2 -d mega2 -c "SELECT id, repo_id, state FROM import_repo_cleanups WHERE path = '/third-party/<repo>' ORDER BY id"
  ```

  `state` 为 `detached` 的行用 `--cleanup-id <id>` 续做；没有 `detached` 行表示没有未完成的清理。此时该路径若仍能 clone，它可能是原来的仓库（摘除没有提交），也可能是期间重新导入的新仓库；先核对（例如看最近的提交）再决定是否重跑，重跑会摘除当时存活的那个仓库。

**保留策略。**清理删除的是元数据：仓库记录与 ref、Monorepo 根树中属于该仓库的挂载点，以及该仓库的 commit、tree、blob 与 tag 行（后者按轮分批清扫，大仓库可能需要多轮）。对象存储中的 blob 字节会保留，服务端没有垃圾回收。清理台账 `import_repo_cleanups` 与审计日志（`kind = import_repo.remove`）永久保留，并记录请求者：HTTP 为 token 名，CLI 为 `operator-cli`。清理不可撤销，再次推送同一路径会导入为一个新仓库（新的 `repo_id`）。已知限制见契约页「ImportRepo 叶子清理」一节。

**兼容性。**存量 ImportRepo 无需数据迁移即可接受后续推送：挂载点只含 `.gitkeep` 且至少有一个分支的存量挂载，会在下一次新建或更新分支的推送时自动补齐挂载来源记录。另有两种存量形态，新建或更新分支的推送会以 `IMPORT_REPO_PATH_OCCUPIED` 拒绝（Tag 推送与只删除分支的推送不受影响）：

- 升级前挂载、其下已有嵌套子仓库的父仓库，按顺序处理：①备份（`git clone --mirror`）并清理子仓库；②向父仓库推送一次新建或更新分支，补齐它的挂载来源记录（没有新内容时可推送一个临时分支再删除）；③之后再重新推送子仓库。在第 ② 步之前推回子仓库，父仓库会再次被拒。
- 没有任何分支的存量挂载：清理只删除它的记录，根树中的占位目录保留，该路径之后仍无法导入，请改用其它路径。存量挂载在补齐来源记录之前，不要用只删除分支的推送删掉它的全部分支，否则会变成这种形态。

清理台账表由升级时的自动数据库迁移创建；0.40.4 起升级还会规范化存量的 ImportRepo 别名路径，见 [`deploy-trunk.md`](./deploy-trunk.md) 第 9.2 节。

### 2.7 视图 URL（只读）

启用与注册方法见[配置指南](./configuration.zh.md)的 `[views]` 条目和[部署指南](./deploy-trunk.md)的视图运维节。HTTP 与 SSH 均可通过 `/.filter/<filter_id>.git`、`/.view/<name>.git`、`/.view/<name>@<version>.git` clone 和 fetch；不带版本的命名 URL 只供人工浏览，Agent 和自动化必须使用 `@version`。视图不是读安全边界，读授权规则与 `/<path>.git` 相同。

视图历史从仓库起点开始投影；即使文件内容相同，视图提交与 `/<path>.git` 提交的哈希也不同。同一个 remote 不得混用这两种 URL。创建新版本后，不带版本的命名 URL 会整体切换历史，已有克隆 fetch 可能遇到非快进，应重新 clone。

视图 URL 只读：HTTP 推送返回 403，SSH 推送返回一行 `ERR view URLs are read-only`。经 HTTP 以 v0 或 v2 使用 `--depth`，或以 v2 使用 `--filter`，服务返回 400，git 报 `RPC failed; HTTP 400`；v0 不宣告 filter，git 会忽略 `--filter` 并完整 clone。SSH 下 depth 和 v2 filter 也被拒，但当前应答是裸文本 `error: …`，git 可能只报告协议错误。

未就绪时，HTTP 返回 503 与 `Retry-After`；SSH 返回一行 `ERR view <filter_id> unavailable: <reason>` 并以退出码 75 结束，git stderr 包含 `remote error: view <filter_id> unavailable`。稍后重试即可。

## 3. 大文件:LFS

- **Git LFS(标准)**:端点 `/info/lfs` 与 `/api/v1/lfs`,stock `git-lfs` 客户端直接可用;LFS 写授权与 Git receive-pack 共用 `git.push_auth`(矩阵见 [`deploy-trunk.md`](./deploy-trunk.md) 第 6 节)。

## 4. HTTP API 使用

Base URL 为 HTTP 服务监听地址。写接口经 `git.push_auth` 鉴权,无凭据 / 坏 token 回 401,path 越权回 403(同 Git 写面)。

### 4.1 产品写(目录与文件)

`POST /api/v1/create-entry`、`POST /api/v1/delete-entry`、`POST /api/v1/move-entry` 和 `POST /api/v1/edit/save` 可创建、删除、移动目录与文件，Monorepo 路径上的写入经过与 `git push` 共用的 MonoWriteQueue 和 path tip。存活 ImportRepo 内部的产品写由该仓库自己处理：`edit/save` 直接写默认分支，不经写入队列，也不做推送那样的 ref 校验；新建、删除与移动不受支持，回 409。成功响应中的 `cl_link` 为 `null`（不会创建 CL）；写入提交后，同栈的 `git clone` 或 `git pull` 可立即读到内容。依赖路径索引的浏览结果可能稍后才更新。请求字段与鉴权契约见 [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md)。

### 4.2 Tags API

Monorepo 路径禁止 Git 客户端推送 Tag，Tag 经此入口管理（ImportRepo 也可以直接用 Git 客户端推送 Tag，见第 2.6 节）:

| 操作 | HTTP |
|---|---|
| 创建 | `POST /api/v1/tags` |
| 列表 | `GET /api/v1/tags/list`(GET-only;`POST` 回 405) |
| 查询 | `GET /api/v1/tags/{name}` |
| 删除 | `DELETE /api/v1/tags/{name}` |

创建和删除请求通过 `git.push_auth` 鉴权；列表与查询请求无需 Authorization。请求字段、路径选择器和授权规则见 [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md)。

### 4.3 只读浏览

`GET /api/v1/status`、`GET /api/v1/file/blob/{object_id}`、`GET /api/v1/file/tree` 及 blob / tree / blame preview 读路径保留;读授权跟随 `git.anonymous_access`。完整路径清单以运行时 OpenAPI 为准(见 4.4),本文不复制端点表。

### 4.4 OpenAPI 与 Swagger UI

- 机器可读契约:`GET /api/openapi.json`(storage-only 下如实不含 CL / issue / user 路由)。
- 交互式文档:`/swagger-ui`。

### 4.5 错误契约

错误类型归属与 HTTP 状态映射集中在 `crate::common::errors`,规则见 [`errors.md`](./errors.md)。

### 4.6 ImportRepo 清理

`POST /api/v1/import-repo/remove` 摘除并清扫 `import_dir` 之下的一个 ImportRepo，只在 storage-only 形态挂载。它要求 `git.push_auth = "token"` 且 token 覆盖该路径；`push_auth = "none"` 时对合法请求一律回 403，请改用运维 CLI `mega2 import-repo remove`。清理语义、保留策略与续做见第 2.6 节，请求与响应契约见 [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md) 的「ImportRepo 叶子清理」。

## 5. 可选服务面

两个已挂载面均为**双重门控**(storage-only 形态 + 各自开关),缺一则整面不存在(裸 404);在非 storage-only 形态下打开开关会拒绝启动。Traces HTTP Git 另由 `[traces].enabled` 控制，启用前须配置部署身份、凭据绑定和目标授权。

- **OCI Distribution `/v2`**:storage-only 且 `[oci].enabled=true` 时挂载,可作容器镜像仓库(docker login 接受 push token 或 Mono access token，没有单独的 token 服务；静态 token 未命中时 /v2 接受 access_token；push_auth=token 时，用户 token 只能读写第一段等于其用户名的仓库)。架构与端点事实源见 [`refactoring/oci.md`](./refactoring/oci.md),启用步骤见 [`deploy-trunk.md`](./deploy-trunk.md) 第 10 节。
- **旧 Agent Session Capture `/api/v1/agent-capture`**：已退场，包括 `[agent_capture]` 配置；携带该节或 `MEGA_AGENT_CAPTURE__*` 环境变量的配置会被服务端显式拒绝启动（fail-closed）。12 条旧 HTTP 路由在任何 profile 都不再挂载，也不出现在运行时 OpenAPI 文档中。Agent 历史改经 scoped traces Git（`refs/libra/traces`）上传、经 `/api/v1/traces` 查询，协议见 [traces 协议](./refactoring/traces.md)。
- **Traces 归档**：示例配置里的 `[traces].enabled` 保持 `false`。打开它必须由操作者写入 `server_id` UUID，mega2 不会在启动时生成这个 id。该开关控制 scoped traces 入口：HTTP Git 见第 5.2 节，SSH 身份、发现和 Git 传输见第 5.3 节。
  - **错误码。**HTTP traces 失败使用稳定错误码：缺认证是 401 `unauthenticated`；未知或无权限的 scope 是 404 `unknown_scope`；非法参数或 cursor 是 400 `invalid_parameter` 或 `invalid_cursor`；`unsupported_schema`、`invalid_capture`、`object_integrity` 和 `trace_history_in_code` 是 409；`response_budget` 是 413；`query_timeout` 和 `search_unavailable` 是 503。错误文本不包含对象 key 或 transcript 正文。
  - **改绑 target。**具名维护操作者用 `mega2 --config <现存配置> traces rebind-target --target <UUID> --path <canonical-path>` 把已有 target 指到新路径（也可以用 `MEGA_CONFIG` 点名配置）。路径必须已经是 canonical 形式，并且当前已经是目录。目标不存在、路径不是 canonical、或目录不存在时都不写库。该命令不生成默认配置，只在工作目录里发现的配置也会被拒绝。
  - **发布重查。**HTTP 发布在同一次数据库事务中重查 credential 仍有效、target 仍在授权路径上处于 active、binding generation 未变，以及调用者对当前路径仍有写权限。解包期间退役 credential 或改绑 target 会拒绝这次发布，tip、membership 和 journal 都保持不变。没有出示 credential 时是 `unauthenticated`。其余重查失败是 `unknown_scope`。
  - **Cedar 快照。**Mono 账户的写权限在这次事务里读取进程当前的 Cedar 快照。解包前复制的快照不能放行这次发布；快照缺失或被标记为 dirty 时拒绝。`off` 不放行这次写权限。`shadow` 按当前 Cedar 决定，不会把代码推送里的 shadow 放行当成 traces 写权限。见[配置指南](./configuration.zh.md)。
  - **Checkpoint 校验。**已发布 checkpoint 的 manifest 若声明了资源，会按声明顺序核对每个 part 的路径、OID、Git 类型和 `byte_len`，以及资源总长度和 content hash；任一不符只把该 checkpoint 标为 invalid，不删除原始归档。已登记的 capture schema 是 metadata 2、manifest 1 和 lifecycle 2；其它版本仍保留归档并标为 unsupported。`created_at` 按 Unix 秒解释，不接受毫秒。`Libra-Parent-Commit` 只作为代码关联字符串保存，不会变成 Git parent。
  - **检索索引修复。**受控恢复 GIN 索引时，把 `MEGA2_TRACES_PG_ADMIN_URL` 指到目标库，先运行 `mega2 --config <现存配置> traces search-index --action inspect --descriptor-file <path>`，再运行 `--action repair --execution-timeout 1800`。预算必须在 60 到 7200 秒之间。repair 会创建缺失索引，或重建确切自有的 invalid 索引；未知或定义不符的对象不会被 DROP。
  - **Keyset 索引。**`mega2 --config <现存配置> traces storage prepare-indexes` 建立 `trace_object_visible_keyset`（`trace_object` 的 `(stream_id, hash_kind, oid)`）和 `trace_ref_update_journal_keyset`（`trace_ref_update` 的 `(stream_id, ref_sequence)`）。文本列使用 `COLLATE "C"`。该命令使用自己的数据库连接，把 `lock_timeout` 设为 30 秒、`statement_timeout` 设为 1800 秒，并且只 DROP 这两个名字上的 INVALID 索引后再重建。其它索引保持不动。它不跑 schema migration。失败时 legacy 表仍可读。
  - **维护 begin。**`mega2 --config <现存配置> traces storage begin --maintenance-id <ID>` 在把 legacy 存储改为 importing 的同一事务里记下 journal 与可见水位。两个 keyset 索引必须已经有效。维护 id 随该代际保存。锁等待上限为 30 秒，扫描上限为 1800 秒。生产 begin 保持关闭，直到后续版本。
  - **维护 abort。**`mega2 --config <现存配置> traces storage abort` 把 importing 或 ready 存储返回 legacy。它按与 begin 相同的表锁顺序，清除本轮水位、导入游标和恢复记录。typed 行与旧对象保留。active 不能中止。锁等待上限为 30 秒，语句上限为 1800 秒。
  - **历史导入。**`mega2 --config <现存配置> traces storage import` 把可见的历史对象复制为 typed 行。进程启动不会运行它。六个限值都必填，没有默认值：`--wal-increment-limit`（字节）、`--archive-delay-limit`（秒）、`--data-probe-id`、`--data-free-floor`（字节）、`--sample-max-age`（秒）、`--orphan-threshold`（没有可见 membership 的 typed blob 行数）。缺任何一个参数时，导入开始前就拒绝。只复制 `visible = true` 的 membership，并且不改 membership 或 `visible`。每一页的 typed 行和游标行在同一个事务里提交。容量停页、损坏对象、tag 或缺少旧键时，游标停在上一页已提交的位置。
  - **历史校验。**`mega2 --config <现存配置> traces storage verify` 按页核对每一个可见成员。commit 和 tree 的 typed 字节必须与旧对象键逐字节一致。blob witness 的大小必须与正文一致，并且按该类型和大小重算对象标识。membership 保持不变。`--read-only` 只做比较，不改变存储状态。身份校验失败不会把存储状态改为 ready。空清单只有在可见源计数为零时才合法。
  - **Ready 复核。**历史校验在不带 `--read-only` 时成功之后，ready 门使用与 begin 相同的维护表锁。它重算 journal 水位，只有该水位和计数仍等于 begin 记下的值，并且可见摘要和计数等于这次校验结果时，才在同一事务里把 importing 改为 ready，并保留水位。任一不符则保持 importing。`--read-only` 不会进入 ready。存储已是 ready 时，`--read-only` 会再做一次历史比较，状态保持不变。存储是 ready 或 active 时，不带 `--read-only` 的校验会被拒绝，状态保持不变。
  - **恢复记录。**存储已是 ready 时，`mega2 --config <现存配置> traces storage record-recovery --maintenance-id <ID> --evidence-fd <FD> --source-digest <HEX> --db-backup-digest <HEX> --object-backup-digest <HEX>` 把这一代 journal 与可见水位，连同操作者传入的两份备份摘要，写入恢复记录。它不激活存储，也不改变存储状态。回执是已经打开的 `--evidence-fd` 读到的字节。这些字节必须是 UTF-8，其 SHA-256 必须等于 `--source-digest`，并且必须包含三行非空内容：`continuous-archive:` 或 `point-in-time-recovery:`、`rpo:`、`restore-drill:`。摘要不符、缺少其中任一行、状态不是 ready、证据描述符打不开，或该维护 id 已经登记过，都不写成功行，状态保持不变。本命令不产生备份。
  - **在途 typed 字节。**统计在途 typed 对象时，把 commit 或 tree 的载荷长度加到准入单例的 `reserved_bytes`，并把同一个数字写入 `trace_typed_reservation.counted_bytes`。预留主键是 stream、幂等键和对象 id。该行还在时，重复调用不再增加。`expires_at` 是写入时刻加上 `TracesProtocolLimits::INGEST_TIMEOUT_SECONDS`。blob 正文不计入。已经可见的对象不增加合计。计数失败时不留下预留行，也不改导入游标。
  - **导入停页。**开始下一导入页之前，用调用方传入的六个限值核对 WAL 增量、归档延迟、数据卷剩余字节，以及没有可见 membership 的 typed blob 行数。这里不设默认值。WAL 增量阈值不是这一页的字节数。数据卷语句是 `SELECT free_bytes, used_bytes, sampled_at, volume_id FROM mega2_volume_sample($1)`，参数只有数据卷探针标识，不读取应用主机磁盘。没有读数、`volume_id` 与探针标识不同，或 `sampled_at` 早于 `--sample-max-age` 秒，都停在已提交游标。`free_bytes` 低于 `--data-free-floor` 时停下；回到不低于该门槛后从同一游标继续。orphan 行数超过 `--orphan-threshold` 时不开始新页。对象存储没有剩余空间读数时不因此停页。在途预留字节不计入 orphan。
  - **筛选。**捕获筛选里，`agent` 按 `metadata.agent_kind` 原值匹配，`code_commit` 按代码关联字符串匹配。`since` 和 `until` 必须是带时区的 RFC3339，统一转换为 UTC，区间是 `[since, until)`，反向区间会被拒绝。session 只要任一 checkpoint 命中就纳入，并按命中 checkpoint 的最新时间排序。
  - **能力上限。**能力预算字段 `max_object_bytes`、`max_metadata_bytes`、`max_manifest_bytes`、`max_pack_bytes`、`max_decoded_bytes`、`max_objects`、`max_new_commits`、`max_delta_depth` 只从固定的 `TracesProtocolLimits` 常量投影，不接受 operator 配置覆盖。同一个 DTO 还包含 `max_tree_depth`、`ingest_timeout_seconds`、`metadata_limit_default`、`search_limit_default`、`text_bytes_default`、`metadata_limit_max`、`search_limit_max`、`text_bytes_max`，同样只从这些常量投影。查询与扫描字段 `query_bytes_min`、`query_bytes_max`、`response_bytes_max`、`candidate_fragments_max`、`scan_bytes_max`、`query_timeout_ms` 也只从这些常量投影。
  - **Capabilities 端点。**`GET /api/v1/traces/capabilities` 的认证方式与 traces Git HTTP 相同，返回 `libra-traces/v1`、配置的 `server_id`、固定的 `http`/`ssh` 与 `sha1`/`sha256`，以及这 22 个 limits。进程索引就绪时 `search_ready` 与 `bounded_scan_supported` 都是 true 且没有不可用原因；索引不可用时两者都是 false，原因为索引状态对应的稳定原因。
  - **Target 解析。**`GET /api/v1/traces/targets/resolve` 只返回已登记且可读的 target，不创建行；凭据必须有 active 的 traces 绑定，未知路径、无读权限或未绑定凭据都是 404。已认证请求缺失 `path`，或 `path` 不是 canonical 项目路径时，返回 400 `invalid_parameter`。
  - **Stream 列表。**`GET /api/v1/traces/targets/{target_id}/streams` 只列出该 target。`source`、`owner`、`epoch` 是精确筛选，默认 limit 是 50，最大是 200。每项返回 `accepted_tip`、`indexed_tip` 和 `status`（`empty`、`indexed` 或 `index_pending`）。未知或无读权限的 target 是 404。
  - **路由挂载。**这些只读路由由 `api_router::merge_traces` 登记，只在 `[traces].enabled` 时挂到 trunk 和 review；关闭时不注册，运行时 OpenAPI 也不列出它们。
  - **投影状态。**只读投影状态返回 `accepted_seq`、`accepted_watermark`、`indexed_seq`、`indexed_watermark`、`index_state`、`unsupported`、`invalid`、`coverage_complete` 与来自验证结果的 `completeness`；索引落后时的空结果不会标为 `complete`，redacted-only 正文也不会标为 `missing_raw`。
  - **Session、checkpoint 与正文。**`GET /api/v1/traces/streams/{stream_id}/sessions` 与 `GET /api/v1/traces/streams/{stream_id}/sessions/{session_id}` 提供单个 stream 的 session 列表与详情，沿用与 traces Git 相同的读授权，并保持固定列表预算：默认 limit 是 50，最大是 200。`GET /api/v1/traces/streams/{stream_id}/sessions/{session_id}/checkpoints` 与其 checkpoint 详情路由提供单个 session 的 checkpoint 列表与详情，沿用相同的读授权与固定列表预算。`GET /api/v1/traces/streams/{stream_id}/sessions/{session_id}/checkpoints/{checkpoint_id}/transcript` 在固定字节预算内读取单个 checkpoint 的正文，截断按 UTF-8 字符边界回退并返回续读 cursor。
  - **检索。**关键词检索按字面匹配：查询先做 ASCII 字母折叠再逐字节比较，`%`、`_` 和 `\` 都不会被当作通配符，超过 256 UTF-8 字节的查询会被拒绝。capabilities 响应同时报告检索就绪状态：`search_ready` 与 `bounded_scan_supported` 在进程索引就绪时为 true，`cjk_index_supported` 取自部署 locale 的实测结果。
  - **分页快照。**分页查询在开始时固定 accepted 与 indexed 水位，cursor 保留该快照，因此之后的新 push 不会改变后续页面的结果。覆盖判定在固定快照上作出：分别报告扫描是否读完整个 scope 与索引是否已追平，因此之后的新 push 不会改变它。
  - **响应预算。**只读响应共用一套预算：search 默认 20 条、最多 100 条，正文默认 16 KiB、最多 128 KiB，整个 JSON 响应最多 1 MiB。超预算整体拒绝，因此客户端读到的 JSON 始终合法。
  - **检索路由。**`GET /api/v1/traces/streams/{stream_id}/search?q=...` 执行关键词检索：每条命中给一个代表 evidence 与出现次数，页面同时报告是否覆盖了整个 scope。

**HTTP 禁用守卫。**当 `[traces].enabled=false` 时，HTTP 的 GET/POST 请求若进入根 `.traces` 保留命名空间，会在业务鉴权、请求解压和读取请求体之前返回 HTTP 404，JSON 错误消息为 `traces locator not found`。此规则覆盖 discovery、upload-pack、receive-pack 及单次百分号解码或点段折叠进入该命名空间的别名；它不查 scope 是否存在，也不会回落到普通 Native/Import 仓库。未进入保留根的普通代码路径保持原分派。

**原始 URL。**规则也检查 LFS 重写前由服务端保留的原始 URL：即使已有代码仓的根名字面为 `%2etraces`，其 `/%2etraces/…` URL 在关闭 traces 时仍按一次解码的保留别名返回 404。启用时本禁用守卫保持该字面根的既有分派。

**SSH 禁用守卫。**SSH 在已有连接认证之后检查 exec 的字面仓库路径；关闭 traces 时，进入根 `.traces` 的 upload-pack/receive-pack 在协议广告、读取 stdin 和普通仓库分派之前返回 `ERR traces locator not found`，exit status 为 1，并结束通道。SSH 路径不作 HTTP 百分号解码；普通嵌套、近似根名及字面 `%2etraces` 保持原分派。普通 SSH 认证和 storage-only 写入限制保持原语义。

**启用后。**启用后的 HTTP Git 使用下述认证与 scope 边界，SSH 身份、发现和 Git 传输见第 5.3 节。详见 [traces 协议](./refactoring/traces.md)。

HTTP traces 支持标准 Git v0 推送以及 v0/v2 引用查询和 fetch。有效凭据必须先通过认证、principal 绑定与目标授权，之后才广告引用或读取请求体；没有凭据或凭据无效时返回带 `WWW-Authenticate` 的 401，已认证但无权限与未知 scope 均返回 404。空 scope 的 discovery 不创建数据库记录。SHA-1 和 SHA-256 使用该 scope 的实际对象格式，fetch 保留原始对象字节。身份与 locator 语法以 [traces 协议](./refactoring/traces.md) 为准；当前候选的 `libra-traces-*` 扩展广告见第 5.3 节，SSH 对象数据面仍待后继交付。

### 5.1 Traces 凭据维护

在服务器上使用显式指定的现存配置运行维护命令；也可用 `MEGA_CONFIG` 指定配置。操作者需要该配置对应的数据库权限。凭据必须已经存在，参数只填写名称或记录 ID，不填写 token 或私钥。将以下带尖括号的占位符替换为实际值：

```bash
mega2 --config config/config.toml traces credentials bind \
  --principal '<principal-uuid>' --namespace static_push_token \
  --credential '<configured-token-name>'
mega2 --config config/config.toml traces credentials bind \
  --principal '<principal-uuid>' --namespace mono_account \
  --credential 'ssh-key:<ssh-key-record-id>'
mega2 --config config/config.toml traces credentials rotate \
  --binding '<binding-uuid>' --namespace mono_account \
  --credential 'access-token:<record-id>'
mega2 --config config/config.toml traces credentials retire \
  --binding '<binding-uuid>'
```

保存成功输出中的 binding UUID，供后续轮换或退役使用。命令要求数据库 schema 与当前二进制一致，不执行迁移。凭据 key、principal、幂等、冲突与退役的完整规则以 [Traces 协议](./refactoring/traces.md) 第 2.6 节为准；这些维护命令不改变 `[traces].enabled` 开关。SSH key 示例使用已经保存的 Mono SSH 公钥记录的实际 ID；SSH login、账户显示名和指纹不是这个记录 ID，也不决定 principal。不要将 token 密文或私钥作为 credential key。

**网站账户与快照读取。** 在 Website 会话模式下启用 Cedar enforce。使用 `traces credentials bind --principal <UUID> --namespace web_account --credential <user.id>`，经非交互标准输入传入单个有效会话 Cookie（`name=value`，至多 8192 字节）。禁止把 Cookie 写进命令参数、环境或日志。回调返回的稳定用户 ID 必须与参数一致。为 `web_<user.id>` 授予相应目标的 `viewRepo` 权限。轮换时使用新用户的 Cookie，撤销使用 `retire --binding <UUID>`。绑定仅用于网页读取，Git 推送仍使用原凭据。

客户端先检查 `GET /api/v1/traces/capabilities` 的 `snapshot_read_version=2`，再按项目、流、会话和检查点读取脱敏正文。分页遇到临时 503 时保留原游标重试。游标失效时重新打开资源。若投影需要修复，在应用迁移后执行 `mega2 --config <path> traces rebuild-snapshots --stream <UUID>`。默认续跑。校验失败时先排查原始归档和日志，再用 `--restart` 丢弃未发布的候选及其校验副本，从头重放。成功切换前保留当前可读代。

### 5.2 HTTP traces Git

HTTP upload-pack 只接受未压缩（identity）或 gzip 的请求体；压缩字节和解压后的命令各不得超过 64 KiB。receive-pack 只接受未压缩请求体。其它编码或损坏的 gzip 返回 400，超过请求预算返回 413。Mono 账户的读取和写入都要求有效 Cedar 授权；`cedar.enforcement=off` 不会放行 traces。

Traces v1 只接收无 delta 的 PACK。为推送仓库设置 `git config pack.window 0`，保持对象为 loose 状态并避免在推送前运行 gc/repack；`--no-thin` 本身不保证没有内部 delta。包含 delta 的请求会整批拒绝，不发布部分引用。每次只允许更新 `refs/libra/traces`；删除和其它引用被拒绝。首次成功推送创建 scope。

显式 fetch traces 引用，例如 `git -c protocol.version=2 fetch <traces-url> refs/libra/traces:refs/libra/traces`；验证 v0 时将版本设为 `0`。普通 clone 默认只选择 heads，不能用它判断 traces 引用是否存在。按凭据管理方式向 Git 提供 Basic 密码或 Bearer token，勿把真实 token 写进 URL 或日志。

upload-pack 请求的 `want` 不属于当前 scope 时返回 404 `unknown_scope`，且不返回 PACK。来自其它 scope 的 `have` 会被忽略：服务不会 ACK，也不会把它用作 delta base。对于当前 scope 内的 `want`，服务返回可独立索引的 pack。

接收与 fetch 分别有独立容量限制。503 `query_timeout` 是可重试的过载或暂时不可用；退避后重试，并检查服务端容量。连接中断或 PACK 校验失败不能视为 fetch 成功。部署条件及占用恢复见[部署指南](./deployment.zh.md)。

**维护清单与 preflight。**旧 Capture 清除只能从受控维护清单开始：运行配置的 object storage、旧 DB scope、每个历史部署位置与运维声明必须一致，任一未知位置或来源冲突都会阻断冻结。provenance 规则见 [traces 协议](./refactoring/traces.md#7-旧-capture-全量清除与接口退场)。任何不可逆删除前都会做全库 preflight：12 张旧表中的每个 scope 都必须属于唯一明确授权的 owner 且 receipt 已完成，未知或清单外 scope 直接阻断。

**Ownership 与 fence。**激活 fence 前，DBA 会把 12 张旧表与 barrier function 的 ownership 转交给专用 maintenance role，并证明旧 app role 是普通角色、不能 ALTER 旧表或禁用 trigger。ownership 准备后，旧 app role 会失去 12 张旧表上的有效 INSERT/UPDATE/DELETE（含直接与 PUBLIC 来源），并以 `has_table_privilege` 与 fence 未激活时的真实拒绝写入证明。部署维护者随后对每个真实 backend 运行外围探针（`scripts/traces_legacy_fence_probe.sh`）：旧角色 DB INSERT 与对象 PUT 都必须被拒绝，缺 fixture 或意外成功即失败。冻结的维护入口是 `mega2 --config <现存配置> traces purge-legacy-capture --action fence --journal <UUID> --maintenance-manifest <路径>`；激活会在同一事务重跑全库 preflight、按 journal 幂等，激活后旧 Capture 写入以稳定 `legacy_capture_fenced`（409）拒绝。

**Inventory 与删除。**`--action inventory` 只在冻结 manifest 的前缀内枚举对象（三种可见性 + 可信遗留前缀），逐个写入 journal item、可幂等重跑，并要求该 journal 的 active fence；无法证明云 backend 原生版本能力时整体阻断。`--action delete` 只删除冻结 inventory 里的对象，每个对象删除后在同一事务推进 journal cursor，因此中断可从首个未标记项续行；只处理 manifest 冻结前缀，`traces/` 与共享 bucket 未授权前缀永不触碰，删除后复扫必须为空，且不 DROP 旧表。

**DROP。**受保护的 DROP 只接受 Verified 完成 receipt：journal 必须 frozen、fence active、inventory 全部删除且复扫为空、历史位置全部已知、backend fingerprint 与 manifest 一致；云 backend 无法证明历史版本、或空安装未显式声明空 inventory 时一律拒绝。

**互操作检查。**双仓互操作检查使用 `MEGA2_TRACES_INTEROP=1 scripts/traces_interop_smoke.sh --case http` 或 `--case ssh` 或 `--case agent` 或 `--case history` 或 `--case ref-reject`，fixture 由运维提供。该 driver 会执行真实的 Libra scoped push 与显式 fetch、拒绝无认证协议请求（401 且带 Basic challenge），并拒绝跨 scope 的 want 与 delta；缺少 fixture 值一律算失败，不能当 skip。fixture 变量与退出码见[traces 协议](./refactoring/traces.md#81-双仓互操作-smoke-drivermtr-5869)。

### 5.3 SSH traces Git

SSH traces 在凭据绑定和授权后支持 scoped Git receive-pack 和 upload-pack。使用保留登录名 `traces`、第 5.2 节的 locator 和 `refs/libra/traces`，并使用绑定到目标 principal 的已验证密钥。例如执行 `git push --no-thin <ssh-traces-url> HEAD:refs/libra/traces`，以及 `git -c protocol.version=2 fetch <ssh-traces-url> refs/libra/traces:refs/libra/traces`；第 5.2 节的无 delta PACK 规则同样适用于 SSH。握手或广告成功不能单独证明对象传输成功。

已授权的 HTTP/SSH discovery 公布 `libra-traces-v1` 和 `libra-traces-server=<server_id>`；只有已有 scope 才公布 `libra-traces-scope=<stream UUID>`，合法空 scope 省略该项，不伪造 UUID。`server_id` 来自持久部署配置，`object-format` 和空广告零 OID 的 40/64 位宽度由授权 metadata 选择的 SHA-1/SHA-256 格式决定。v2 discovery 仅用于 upload-pack/read；已授权的已有 scope 会广告真实 traces tip；空 scope 不伪造 tip。已有 scope UUID 本身不代表 PACK 传输完成。普通代码 discovery 不通告这些 traces 专属能力。

- 保留 SSH login `traces` 拒绝 none-auth。其它 login 即使获准匿名读取普通代码，也不能匿名访问 traces。principal 来自验证后的凭据和显式 binding，不来自 login 或同名 Mono 账户。
- 静态 push token 按 `static_push_token / <配置token名称>` 绑定；Mono SSH 公钥按 `mono_account / ssh-key:<实际记录ID>` 绑定。公钥必须完成签名认证，仅提出一把 key 不产生准入身份。同一指纹的来源不唯一、密钥被删除或同 ID 来源被替换时，拒绝使用旧身份继续执行 traces 命令。
- 先验证连接的真实凭据并确认其当前来源仍有效，再允许 scope 或 target 查询。所有 traces 命令在准入和广告之前都须通过 active binding 及对应目标权限检查：upload-pack 要求目标项目 read，允许有该权限的非 owner 共享读取；已有 scope 的 receive-pack 同时要求 scope owner 和目标项目 write，仅是 owner 或仅有 write 均不够。合法空 scope 按 Create 的 write 授权处理，不伪造已有 owner。静态 token 还须覆盖 target 路径；未配置下述范围映射的 Mono SSH key 使用与该命令对应的当前有效 Cedar 权限，`off` 不放行，`shadow` 按真实 Cedar 决定，不能把普通代码的 shadow 放行当作 traces 权限。
- 只有真实 traces locator 且通过上述检查，才允许 storage-only 下受限的 TraceRepo receive-pack 命令准入。普通代码和其它视图不获得该例外；原 `git.ssh_receive_pack=false` 配置与普通代码写入拒绝保持。关闭 traces 时的根保留命名空间拒绝和无 fallback 边界保持。

**SSH key 路径范围。**在 `git.push_auth="token"` 的 storage-only 部署中，可为已保存的 SSH key 显式配置路径范围。假设真实 SSH key 记录 ID 为 `123`，配置一个名称为 `trace-ssh-key:123` 的静态令牌，填入受保护的 token secret 和允许路径（例如 `paths = ["/project"]`）；再用 `traces credentials bind` 将 `mono_account / ssh-key:123` 与 `static_push_token / trace-ssh-key:123` **分别绑定到同一 principal UUID**。

**绑定与访问。**两项绑定均须有效，签名验证通过的 key 才能在该令牌范围内读写 traces；两个绑定不同主体、缺失或退役时拒绝，不回退到 Mono Cedar。已有 scope 写入仍要求 owner。密钥客户端不发送 token secret，但该静态 token 仍可用于既有 HTTP/SSH 密码认证，必须保密。

**路径与变更。**路径省略或空列表沿用静态 token 的全仓范围；若需限制必须明确列出路径。配置变更需要重启，轮换到不同 key 记录 ID 时须更新令牌名与绑定。未配置该名称时，Mono SSH key 的现有 Cedar 语义保持不变；普通代码 SSH 不使用此映射。

同一服务进程中的 HTTP 与 SSH 共用一个 receive 容量和独立的一个 fetch 容量。连接中断不能证明已开始的数据库提交是否完成；决定后续动作前应检查实际 ref。ingest 截止时间不保证 COMMIT 或 rollback 清理的完成上界。

SSH 的拒绝通过认证失败或受控通道错误、退出和关闭反馈；未知 scope 与已认证但无权限请求使用相同的受控 ERR，不泄露 scope 存在性。第 5 节的 HTTP 状态码不是 SSH 握手状态。凭据维护与身份来源的完整规则见 [Traces 协议](./refactoring/traces.md) 第 2.6 节。

## 6. 配合 Libra 使用

mega2 服务端本身不含内置 Web UI（浏览器工作区请使用开源项目 [MegaUI](https://github.com/gitmono-dev/megaui)）。在终端访问独立运行的 mega2 服务时，Libra 的 `libra mega2 browser` 提供基础远程目录浏览，以及受支持的目录和 Tag 列出、创建、删除等操作；这些操作不替代 Git 客户端的 clone、fetch、push:

```bash
libra mega2 browser
```

该 TUI 逐层浏览远程目录，支持创建、删除、移动、重命名目录；Tag 面板可列出、创建和删除根 Tag，创建和删除需要写入凭据。它读取 Mega2 的远程目录与 Tag 数据，不执行 Git clone、fetch、push。sha256 / blake3 对象格式同样只在 Libra 客户端下可用(见 2.4)。

## 7. CLI 速查

[首次迁移自动登记](deployment.zh.md#snowflake-发号进程)只适用于能确认没有签发历史的新环境。`authz bootstrap-admin` 和 `debug storage-smoke` 也会构建完整应用上下文，请按部署要求为这些任务和所有服务副本统一设置 `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER`。已迁移库、`service init` 和 `import-repo remove` 需要现有准入记录。遇到 `marker_missing` 时先核对数据库身份和割接状态。

旧版迁入、回退后重升、恢复或克隆前，禁用调度并隔离全部旧实例，排空共享 Redis 分配域所有库的 `0..=63` 槽位和无租约的旧进程。按[停机割接步骤](deployment.zh.md#snowflake-发号进程)核实历史，先恢复首库，再逐库加入，全部核验后才启动。

`service migrate` 不启动 Vault。若 Redis 使用引用，请在[显式确认](deployment.zh.md#snowflake-发号进程)时仅为该进程安全注入同端点和逻辑库的 `MEGA_REDIS__URL`。移除覆盖后再执行 `service init`。

`service init` 和 `import-repo remove` 成功、失败或收到退出信号时，最多用 1 秒归还 Snowflake 槽位。正常清理保留原退出码。若租约已丢失，进程返回 1。SIGINT 返回 130，SIGTERM 返回 143。中断删除时，若输出含 `--cleanup-id`，请用同一路径和该编号继续。收到 SIGTERM 或强杀后可能没有提示，重试前先按 [2.6 节](#26-importrepo-生命周期)核对清理记录。若归还超时或进程被强杀，保留预留窗口，等租约自然到期后再重试固定槽。不要手工删除租约或降低高水位。

全局参数为 `--config <PATH>`（环境变量 `MEGA_CONFIG`）和 `--profile <NAME>`（环境变量 `MEGA_PROFILE`，加载同目录的 `config.<profile>.toml`）。配置加载顺序、环境变量覆盖、未知字段拒绝与热加载白名单见 [`refactoring/config.md`](./refactoring/config.md)。新库完成[割接](deployment.zh.md#snowflake-发号进程)后，运行 `mega2 service init --yes` 会根据 `root_dirs` 创建初始 Monorepo，然后退出，不会启动监听；目录默认值见带注释的 [`config/config.toml`](../config/config.toml)。

| 命令 | 用途 |
|---|---|
| `mega2 service migrate [--confirm-snowflake-cutover]` | 普通迁移不访问 Redis。仅完整应用先迁移空库时可自动登记。独立初始化前停写，核对已有健康绑定，或确认未绑定库从未签发 ID，再使用显式选项。 |
| `mega2 service migrate --confirm-snowflake-cutover --recover-snowflake-through <epoch_ms>` | [单库历史恢复](deployment.zh.md#snowflake-发号进程)会更换整个分配域的代号。先隔离并排空所有写入者，提供经审计的 UTC 毫秒上界，核对新代号后再启动。 |
| `mega2 service migrate --confirm-snowflake-cutover --recover-snowflake-through <epoch_ms> --join-snowflake-generation <uuid>` | [共享域后续库](deployment.zh.md#snowflake-发号进程)使用首库的代号和相同上界。所有成员登记完成后才能领取首笔租约。 |
| `mega2 service init --yes` | 初始化空 Monorepo 并退出(不启动监听);空卷 bootstrap 的固定动作。 先迁移并完成本库的显式割接，重复调用也要求 Redis 准入。 |
| `mega2 service http --host 0.0.0.0 -p 8000` | 启动 HTTP 面(Git smart HTTP + LFS + `/api/v1` + 可选 OCI / Traces);与 Dockerfile 默认 CMD 一致 |
| `mega2 service ssh [--ssh-port 2222]` | 启动 SSH 面（storage-only 普通代码只读；scoped traces Git 与身份见 5.3）；standalone 形态要求 `cedar.enforcement=off`，否则改用 `multi` |
| `mega2 service multi http ssh` | 单进程同时启动 HTTP + SSH(共享授权快照) |
| `mega2 path provision --server <URL> <PATH>` | 开通 Monorepo 路径(首次推送前,见 2.5);token 只从环境变量 `MEGA2_TOKEN` 读取,不读配置文件 |
| `mega2 import-repo remove --path <P> --yes [--cleanup-id <ID>] [--max-rounds <N>]` | 在服务器上清理 ImportRepo(storage-only;`--config` 放在 `import-repo` 之前或设 `MEGA_CONFIG`);结局行与退出码见 2.6 |
| `mega2 --config <现存配置> traces rebind-target --target <UUID> --path <canonical-path>` | 把已有 trace target 指到已经是目录的 canonical 路径（第 5 节）。不生成默认配置 |
| `mega2 --config <现存配置> traces rebuild-index --stream <UUID> --index-version <N>` | 将指定 stream 的已索引连续前缀重建到新索引版本 |
| `mega2 --config <path> traces rebuild-snapshots --stream <UUID> [--restart]` | 从 Git 归档重建指定流的快照投影 |
| `mega2 --config <现存配置> traces storage prepare-indexes` | 在独立连接上用 `COLLATE "C"` 建立 `trace_object_visible_keyset` 与 `trace_ref_update_journal_keyset`（第 5 节） |
| `mega2 --config <现存配置> traces storage begin --maintenance-id <ID>` | 记下水位并把 legacy 存储改为 importing。生产 begin 保持关闭，直到后续版本（第 5 节） |
| `mega2 --config <现存配置> traces storage abort` | 把 importing 或 ready 存储返回 legacy，并清除本轮水位、游标和恢复记录（第 5 节） |
| `mega2 --config <现存配置> traces storage import --wal-increment-limit <BYTES> --archive-delay-limit <SECONDS> --data-probe-id <PROBE> --data-free-floor <BYTES> --sample-max-age <SECONDS> --orphan-threshold <COUNT>` | 从已提交游标导入可见历史对象。六个限值都必填（第 5 节） |
| `mega2 --config <现存配置> traces storage record-recovery --maintenance-id <ID> --evidence-fd <FD> --source-digest <HEX> --db-backup-digest <HEX> --object-backup-digest <HEX>` | 登记这一代 ready 水位和操作者传入的备份摘要。存储状态保持 ready（第 5 节） |
| `mega2 --config <现存配置> traces credentials bind --principal <UUID> --namespace <NAMESPACE> --credential <KEY>` | 显式绑定已有凭据（第 5.1 节） |
| `mega2 --config <现存配置> traces credentials rotate --binding <UUID> --namespace <NAMESPACE> --credential <KEY>` | 轮换已有绑定的凭据（第 5.1 节） |
| `mega2 --config <现存配置> traces credentials retire --binding <UUID>` | 退役绑定并保留历史（第 5.1 节） |
| `mega2 config validate [--resolve-secrets] [--show-sources]` | 启动前校验配置;自动化加 `--deny-warnings` |
| `mega2 config init [-o PATH] [--force]` | 生成安全的起始配置文件 |
| `mega2 config secret ref/set/check/rotate` | 管理 vault 承载的配置密文(SecretRef) |
| `mega2 config vault backup/restore/rekey/reset` | vault core key 运维(后三者破坏性,需 `--force`) |
| `mega2 debug storage-smoke [--key ...]` | 隐藏命令:对象存储读 / 写 / 删冒烟,不出现在顶层帮助 |

`authz-audit` 子命令面向 review 形态的授权审计;storage-only 下 `cedar.enforcement` 恒为 `off`,日常用不到(review 形态口径见 [`manual/authz.md`](./manual/authz.md))。

`traces rebuild-index` 需要 `--config` 或 `MEGA_CONFIG` 指定现存配置。命令固定并报告 `accepted_seq` 与 `indexed_seq` 水位，只重放该 stream 已 indexed 的连续前缀；逐 sequence 提交使中断后的相同命令可安全重跑。它不改 raw 对象、accepted tip 或 journal 状态。

`traces storage begin` 需要 `--config` 或 `MEGA_CONFIG` 指定现存配置，以及 `--maintenance-id`。它在把 legacy 存储改为 importing 的同一事务里记下 journal 与可见水位。两个 keyset 索引必须已经有效。锁等待限制为 30 秒，扫描限制为 1800 秒。生产 begin 保持关闭，直到后续版本。

`traces storage abort` 需要 `--config` 或 `MEGA_CONFIG` 指定现存配置。它从 importing 或 ready 在一个事务里返回 legacy，锁顺序与 begin 相同，并清除本轮水位、导入游标和恢复记录。typed 行与旧对象保留。active 不能中止。

`traces storage import` 需要 `--config` 或 `MEGA_CONFIG` 指定现存配置，以及命令表里的六个限值。进程启动不会运行它。它只复制 membership 为可见的历史对象，不改 membership 或 `visible`。一页的 typed 行和游标行一起提交。停页时游标留在上一页已提交的位置。

`traces storage record-recovery` 需要 `--config` 或 `MEGA_CONFIG` 指定现存配置、ready 代际的维护 id、一个已打开的证据描述符，以及三个小写 SHA-256 十六进制摘要。它把已保存的水位和两份备份摘要写入恢复行。证据字节的 SHA-256 必须等于 `--source-digest`。回执必须写明持续归档或时间点恢复、RPO，以及一次恢复演练。它不激活存储，也不改变存储状态。摘要不符或维护 id 重复时不写成功行。

完整 flag 列表见 `--help` 与 `src/commands/`。Compose 启动和 smoke 命令示例见 [`deploy-trunk.md`](./deploy-trunk.md) 第 8 节；本地开发与测试入口见 [`development.md`](./development.md)。

## 8. 相关文档

| 主题 | 文档 |
|---|---|
| 使用与开发指南(快速开始 / 进阶场景 / 配置 / 部署 / 架构 / 贡献) | [`quick-start.zh.md`](./quick-start.zh.md) · [`recipes.zh.md`](./recipes.zh.md) · [`configuration.zh.md`](./configuration.zh.md) · [`deployment.zh.md`](./deployment.zh.md) · [`architecture.zh.md`](./architecture.zh.md) · [`contributing.zh.md`](./contributing.zh.md) |
| 仓库路径、分支、Tag、推送规则与 ImportRepo 生命周期 | 本指南第 1–2 节 |
| 初始化目录布局与配置 | [`manual/monorepo-init.zh.md`](./manual/monorepo-init.zh.md) |
| trunk / storage-only 部署与 Compose 栈 | [`deployment.zh.md`](./deployment.zh.md) · [`deploy-trunk.md`](./deploy-trunk.md) |
| 配置键与环境变量 | [`config/config.toml`](../config/config.toml)(注释样例)、[`refactoring/config.md`](./refactoring/config.md) |
| Git 协议兼容性 | [`refactoring/protocol.md`](./refactoring/protocol.md) |
| trunk 推送设计与 MonoWriteQueue | [`refactoring/trunk-push.md`](./refactoring/trunk-push.md) |
| 目录 / 文件写与 tag 契约 | [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md) |
| OCI registry | [`refactoring/oci.md`](./refactoring/oci.md) |
| Agent Traces 轨迹归档 | [`refactoring/traces.md`](./refactoring/traces.md)（旧 Agent Capture 已退场，历史见 [`refactoring/agent-capture.md`](./refactoring/agent-capture.md)） |
| 错误模型 | [`errors.md`](./errors.md) |
| 认证与授权边界(review 形态) | [`manual/authz.md`](./manual/authz.md) |
| 本地开发与测试 | [`development.md`](./development.md) · [`contributing.zh.md`](./contributing.zh.md) |


### 旧 Capture 验收部署的维护准备

新建专用验收部署须先固定仍支持 Capture 的旧镜像 digest，通过旧 HTTP 接口写入可核对的样例会话和对象；记录唯一 deployment、tenant、实例和存储位置。新建部署的结果只覆盖该部署。升级后移除 `[agent_capture]` 和旧事件过滤；现版本不会重新开启旧 Capture。

维护连接必须显式指定配置，schema 先由正式升级步骤准备；下列命令只检查 schema，不自动迁移。先生成并人工核对三类输入 JSON（字段结构见 [traces 协议](./refactoring/traces.md#7-旧-capture-全量清除与接口退场)）：provenance manifest 包含 deployment、backend、历史位置、scope 和 operator 声明；scope manifest 包含 `bucket_scope`、owner 授权与 receipt；role plan 包含不同的 `app_role`、`maintenance_role`。role plan 的角色须由 DBA 事先创建，旧 app 不能是超级用户。

```bash
mega2 --config maintenance.toml traces prepare-legacy-capture --action freeze --input provenance.json
mega2 --config maintenance.toml traces prepare-legacy-capture --action preflight --input scopes.json
mega2 --config maintenance.toml traces prepare-legacy-capture --action prepare-roles --input roles.json
mega2 --config maintenance.toml traces prepare-legacy-capture --action revoke-dml --input roles.json
```

使用 `freeze` 实际输出的 journal UUID；不能自行编造 journal 或直接写 journal 表。`preflight` 非零退出时先核 owner 范围。角色准备和撤权必须在激活 fence 前完成；随后按现有 `purge-legacy-capture --action fence|inventory|delete|drop` 流程使用同一 journal。准备入口不删除对象或表，任何失败都不算完成准备。部署控制面禁止旧 writer 恢复、旧镜像重启后的 DB/对象写拒绝、12 表缺失及新 traces 读写仍需分别留存实际收据。现有外围脚本仅发起凭据探针，不能独自证明旧镜像已被执行。

### GitHub 出站同步 Operator API

storage-only HTTP 服务在 `/api/v1/github-sync/bindings/{id}/status` 提供只读状态查询（`OX-15`、`OX-77`、`OX-53`）。请求必须携带 `[[github_sync.operator_tokens]]` 中配置的 operator token（支持 `Authorization: Bearer <token>` 或 `Authorization: Basic <base64(user:token)>`），且范围同时覆盖目标 binding ID（或 `"*"`）与 `status` 动作；不接受 `git.push_tokens`、浏览器会话或 `push_auth = "none"`。响应返回 `binding_id`、`state`、`reason`、本地原生 `main` OID（`local_main_oid`）、最近一次持久化远端 tip 观察（`last_observed_remote_tip`、`observed_at`，无观察时返回 `null`）以及与写命令 CAS 读取同一游标快照的封闭 `cursor` 投影（`last_pushed`、`in_flight_new_oid`、`generation`）。远端 tip 仅代表持久游标中的历史观察，不在 GET 内实时 SSH advertise，也不暗示实时新鲜度；已授权但未知的 binding ID 返回 `404`。

如需中断在途推送且不改写远端历史，可使用具 `abort` 权限的 operator token 调用 `POST /api/v1/github-sync/bindings/{id}/abort`（`OX-16`）。对非活动状态（`idle`/`parked`/`disabled`）返回幂等 `200` 且不写游标；对活跃 `in_flight` 先完成 fail-closed 具名审计，再经 generation CAS 将游标置为 `parked`（`operator_abort`）并保留 `in_flight` intent 以支持 Q4 自完成，同时取消本机阻塞发送（并发 generation 竞争返回 `409`，审计失败返回 `500`）。

在带外完成远端对齐、使 GitHub `refs/heads/main` 与本地 monorepo `main` OID 一致后，可使用具 `cursor_reset` 权限的 operator token 调用 `POST /api/v1/github-sync/bindings/{id}/cursor-reset`，携带 JSON `{ "expected_remote_tip": "<40位十六进制>", "expected_local_oid": "<40位十六进制>" }`（可选 `expected_generation`）（`OX-17`）。服务端校验 `parked` 状态与 `generation`（`OX-45`），强制重新执行实时 SSH `advertise` 与本地 `main` 读取（`OX-78`）并验证两端非零 tip 相等，先完成 fail-closed 具名审计（`OX-46`），再经 generation CAS 推进 `last_pushed`、清除 `in_flight` 并解除 park 置为 `idle`（`OX-137`），全程不发送任何 `receive-pack` 命令（tip/状态/CAS 冲突返回 `409`，审计失败返回 `500`）。

当确实需要以本地 monorepo `main` 显式覆盖远端第三 OID 分歧历史时，须使用显式授予 `force` 权限的 operator token（仅有 `cursor_reset` 返回 `403`）调用 `POST /api/v1/github-sync/bindings/{id}/force`，携带 JSON `{ "expected_remote_tip": "<40位十六进制>", "expected_local_oid": "<40位十六进制>" }`（可选 `expected_generation`）（`OX-18`）。服务端要求处于 `parked` 且远端为既不等于 `local_oid` 也不等于 `last_pushed` 的第三 OID，完成实时两端复核（`OX-45`/`OX-78`）与 fail-closed 具名审计（`OX-46`）后才调用 `OX-79` 发送 `old=expected_remote_tip new=expected_local_oid refs/heads/main`，仅在 `unpack ok` + `ok refs/heads/main` + exit 0 时收敛游标解除 park（`OX-106`/`OX-102`）；远端 `ng` 返回 `409`，unpack/timeout 等失败返回 `500`，均保持 `parked` 与原 `last_pushed` 不变。


**维护停止条件。**

- 缺少写明持续归档、RPO、一次恢复演练的 DEP-03 回执时不得开始维护
- 隔离级不是 read committed 时不得 begin
- 存在进行中的 GIN 时不得 begin
- 索引不是 indisvalid 时不得 begin
- 缺少 DEP-05 卷采样回执时不得 begin
- 每个 sampled_at 最多准入实例上限乘 4 笔，已结束的也计入，未结束时更晚样本不清零笔数，全部结束后下一笔要等严格晚于最晚结束时刻的 sampled_at，探针写出间隔不超过探针新鲜秒数，预留过期不算结束，数据关系大小未盖住数据未确认字节时只达整笔预算也不准入，free_bytes 样本不严格晚于计入发布的结束时刻时关系大小变大也不准入，WAL 未确认字节未经操作员声明清掉时只达整笔预算也不准入
