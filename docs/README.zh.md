# Mega2 文档导航

[English](README.md) · 中文

Mega 是第一代 Monorepo 平台；Mega2 是面向 Agent 的第二代引擎，重点提供 Monorepo 引擎与 Agent Traces 归档。Agent 场景推荐组合使用 Mega2、[MegaUI](https://github.com/gitmono-dev/megaui)、[ScorpioFS](https://github.com/gitmono-dev/scorpiofs) 和 [Libra](https://libra.tools)：Mega2 托管 Monorepo 并提供 Traces 归档与检索接口，MegaUI 提供开源浏览器工作区（代码浏览、Change List、Issue、实时协作文档、聊天与 Agent 会话），ScorpioFS 将仓库挂载为本地文件系统，Libra 为 Agent 提供版本控制工作流和终端浏览入口。

Mega2 服务端本身不含内置 Web UI。如需浏览器工作区，可将 Mega2（`review` 模式）与开源项目 [MegaUI](https://github.com/gitmono-dev/megaui) 组合部署；在独立的 `trunk / storage-only` 模式下，可运行 `libra mega2 browser --server <URL>` 打开 Libra 终端浏览器：它逐层浏览远程目录，支持创建、删除、移动、重命名目录，并可列出、创建和删除根 Tag；创建或删除需要写入凭据。该命令不替代 Git 客户端的 clone、fetch、push。

按你的任务从这里开始。快速开始和使用指南面向使用者；配置、部署和开发文档面向运维人员与贡献者。子系统契约和计划记录保留在各自目录中。

## Mega2 核心能力

| 能力 | 说明 | 深入阅读 |
|---|---|---|
| Monorepo 引擎 | 托管代码目录与 Git 仓库；Git 客户端负责 clone、fetch、push，Libra browser 提供基础远程目录浏览和 Tag 操作。 | [使用指南](user-guide.zh.md) |
| Agent Traces 轨迹归档 | 面向 Agent 的会话历史与操作轨迹归档能力。经专属 Git 引用（`refs/libra/traces`，HTTP/SSH）上传，经只读 API（`/api/v1/traces/*`）查询与全文检索；具备独立的身份绑定与协议限制。注：旧版 `[agent_capture]` HTTP 接口已退场。 | [使用指南](user-guide.zh.md#5-可选服务面) · [Traces 协议](refactoring/traces.md) · [配置参考](configuration.zh.md) |

LFS、OCI、构建产物、Vault、通知和配置等其他能力见[进阶使用场景](recipes.zh.md)、[使用指南](user-guide.zh.md)及[配置参考](configuration.zh.md)。

## 开始使用

| 任务 | 文档 |
|---|---|
| 在本机启动 mega2 并完成首次推送 | [快速开始](quick-start.zh.md) |
| 查看仓库迁移、LFS、OCI、构建产物和数据持久化示例 | [进阶使用场景](recipes.zh.md) |
| 了解 Git、HTTP API、Libra 和 CLI 操作 | [使用指南](user-guide.zh.md) |

## 配置与部署

| 任务 | 文档 |
|---|---|
| 查找配置来源、SecretRef、热加载和校验方式 | [配置参考](configuration.zh.md)；完整配置项见 [`../config/config.toml`](../config/config.toml) |
| 部署或加固 trunk / storage-only 服务 | [部署指南](deployment.zh.md)；运行规则见 [trunk 部署手册](deploy-trunk.md) |
| 使用 `deploy-local.sh` 安装并验证 Mega2 与 MegaUI 全功能 | [安装与集成测试指南](test/install-integration-test.zh.md) |
| 配置 Cedar 访问控制（用户、用户组、路径 ACL 与 enforcement） | [Cedar 访问控制使用与配置指南](cedar-access-control.zh.md) · 生产运维见 [认证与授权手册](manual/authz.md) |
| 配置授权边界或初始化 Monorepo 目录 | [认证与授权手册](manual/authz.md) · [架构设计](architecture.zh.md) · [初始化手册](manual/monorepo-init.zh.md) |

## 开发与贡献

| 任务 | 文档 |
|---|---|
| 本地构建、运行测试和启动集成测试服务 | [本地开发与测试](development.md) · [贡献指南](contributing.zh.md) |
| 了解模块边界、数据存储和写入流程 | [架构设计](architecture.zh.md) |
| 准备代码改动、运行提交门禁和新增模块 | [贡献指南](contributing.zh.md)；仓库约定见 [`../AGENTS.md`](../AGENTS.md) |
| 查阅错误类型和 HTTP 状态码的对应规则 | [错误模型](errors.md) · [架构设计](architecture.zh.md) |

## 子系统与历史记录

- [`refactoring/`](refactoring/README.md)：配置、协议、存储、Vault、通知等子系统的契约和实现记录。部分文档记录了演进过程；涉及当前行为时，请以源码和配置为准。
- [`plan/`](plan/README.md)：任务卡、路线图和计划模板。计划记录的是决策与工作安排，不代表当前实现状态。
- [`gap/`](gap/README.md)：竞品差距分析与待办线索。
- [OOM / SIGKILL 排查记录](debug-oom-kill-monitoring.md)：内部故障排查记录（非用户指南），记录作者本机测试进程被终止时的诊断与监控方法。
