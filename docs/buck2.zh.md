# Mega2 的 Buck2 测试

## 用 Buck2 运行原生测试和完整门禁

先升级 Orion2 Server、Worker、Agent 和 MegaUI 并完成数据库迁移。旧任务和未指定 operation 的请求默认执行 build。重试沿用原操作，切换操作需要换一个幂等键。用户登录后，向 `POST /api/mega/cls/{n}/checks/trigger` 提交同源请求，带上新的 `Idempotency-Key`。

| 请求体 | 执行范围 |
| --- | --- |
| `{"targets":["//:mega2-smoke","//:mega2-test"]}` | 旧版构建及 CLI 断言 |
| `{"operation":"test","targets":["//:mega2-native-test"]}` | 原生 Buck2 测试和三条 CLI 断言 |
| `{"operation":"test","targets":["//:mega2-all-tests"]}` | 仅对指定版本开放的完整仓库门禁 |

在 CL 的 Checks 页核对提交、版本、日志和签名结果。启用 `--require-checks` 后失败应阻止合并。原生测试通过仅证明三条 CLI 断言通过。完整测试需要另行启动受信任执行器。

### 仅在受信任的独立 Linux 测试栈中启用

使用已安装 stable Rust、Clippy、nightly rustfmt、cargo-nextest 0.9.143、Python 3.11 以上、protoc、pkg-config、OpenSSL 开发头文件、PostgreSQL 客户端（psql）、curl 及本地 Docker 的主机。按 [Compose 说明](orion-compose.md) 准备镜像和 SDK，参照[英文命令](buck2.md#run-a-full-gate-on-a-trusted-linux-host)执行。向服务器指定已审查的本地 Git commit 和独立的构建缓存路径。每次先启动一次性执行器，看到 Ready 后再提交测试。重试时更换结果目录并重新启动执行器。

在此模式下，Buck2 容器仅挂载私有 Unix 套接字和只读客户端。宿主进程只运行操作人指定的 Git 归档，按路径和文件内容与挂载工作区比对，保留归档中的权限。持有套接字的客户端能触发这个预先批准的任务。代码、测试和构建脚本能访问宿主 Docker，必须预先审查。禁止在不受信任的公共 CL 池启用或共享此缓存。

旧版存储隔离探测直接调用宿主机上的 psql 和 curl。可信执行器在接受任务前会检查两者能否在当前 PATH 中运行。

请用支持 `ORION_BUCK2_TEST_TIMEOUT` 的 Orion2 重建 agent 和 SDK。固定版本的 Buck2 执行器默认超时为 600 秒。受信任的 Compose 配置只对单独请求的 `//:mega2-all-tests` 生效。仓库脚本、测试执行器和 worker 的超时依次为 13,800、14,100 和 14,400 秒，给清理留出时间。其他测试使用原来的超时。客户端无法传入执行器参数。

每次测试使用独立的 Compose 项目、服务和动态回环端口，复用 nextest 的并发分组。运行过程中连接中断、主动取消或超时都会触发子进程回收和独立资源清理。完整日志、清单、JUnit、seam 输出、逐项结果和指标保存在执行器指定的结果目录。内存指标取单个子进程峰值，块读写统计来自 Linux 子进程资源计数，不包含 Docker 服务。包含 Kubernetes 相关检查的脚本会被单独列出，默认门禁不包含这些额外环境测试。
