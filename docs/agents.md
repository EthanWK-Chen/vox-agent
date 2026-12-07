# AI Agent 研发上下文与护栏约束（VoxAgent）

本文件为参与 VoxAgent 开发的 AI Coding Agent 提供全局上下文与硬性工程纪律。在编写代码、创建分支或修改配置前，必须先阅读本文件与目标模块的 Spec。

## 1. 核心工程红线

1. **分支命名**：一律使用 `{feature}-dev`（例如 `infra-dev`、`call-control-dev`、`voice-agent-dev`、`dialer-console-dev`），不使用 `feat/...` 或其他前缀。
2. **DDD 业务命名**：`apps/` 下的一级目录及内部业务包必须按业务领域命名（`call-control`、`voice-agent`、`dialer-console`），**严禁**出现 `java-control`、`python-agent`、`web` 等以技术栈/语言命名的目录或包。
3. **领域层纯净性**：`apps/call-control` 的 `domain` 层不得引入 Spring 注解、JPA/MyBatis 实体注解、LiveKit SDK 类或 HTTP DTO。外部集成一律通过端口与适配器放在 `infrastructure` 层。
4. **SDD 规范驱动纪律**：
   - 动工前先阅读 [`specs/m1-contracts.md`](./specs/m1-contracts.md) 与对应的 `specs/issue-x-*.md`。
   - 若需要修改 HTTP 字段、LiveKit Room Metadata 结构或实时字幕协议，**必须先更新 `specs/m1-contracts.md`**，再同步修改关联端代码。
5. **敏感信息与本地目录隔离**：
   - 严禁在代码或配置文件中硬编码任何真实密钥；新增配置项必须同步在根目录 `.env.example` 提供安全的占位示例。
   - `/.env` 与 `/docs/` 已配置在 `.gitignore` 中，不要使用 `git add -f` 强行追踪它们。
6. **节点交付同步更新入口与使用指南**：每个 Issue 实现完成后，必须同步更新根目录 `Makefile` 以及 `README.md`（含根 `README.md` 与对应子模块 `apps/<module>/README.md`）中的使用指南。

## 2. 本地环境执行提示（Windows + WSL + Docker）

- 宿主环境为 Windows（PowerShell 7），基础服务（Redis、MySQL、LiveKit）通过根目录 `compose.yaml` 运行。
- 若本机 PowerShell 未安装 GNU `make`，可通过 `wsl.exe -d Ubuntu-22.04 -- make dev` 调用（详见根 `README.md`）。
- 本地宿主机与容器内的 LiveKit WebRTC 连通依赖 `infra/livekit/livekit.yaml` 中的 `rtc.node_ip: 127.0.0.1` 与 `rtc.use_external_ip: false`，请勿随意改动该网络配置。
