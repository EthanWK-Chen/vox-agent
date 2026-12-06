# VoxAgent

外呼对话流编排与状态机控制

## 本地开发环境

启动 Docker Desktop 的 Linux 容器引擎，确认 `docker info` 和 `docker compose version` 可用。`make dev` 需要 GNU Make 和支持 `up --wait` 的 Docker Compose V2。

首次启动时，在仓库根目录用 PowerShell 7 执行以下命令。已有 `.env` 时直接从 `make dev` 开始。

```powershell
Copy-Item .env.example .env
make dev
make ps
```

如果 GNU Make 安装在 WSL Ubuntu 22.04 中，且 Docker Desktop 已启用该发行版的 WSL 集成，可以从仓库根目录的 PowerShell 执行以下命令。

```powershell
wsl.exe -d Ubuntu-22.04 -- make dev
wsl.exe -d Ubuntu-22.04 -- make ps
```

如果 WSL 找不到 Linux 版 `docker`，可以在目标后加 `DOCKER=docker.exe`，调用 Windows 版 CLI。两版 CLI 解析的配置挂载路径不同，切换时 Compose 会重建 LiveKit 容器。

`make dev` 在三个服务均通过健康检查后返回。`make logs` 跟踪最近的日志，`make down` 停止并移除容器，保留 MySQL 数据卷。这些目标也支持上面的 WSL 调用方式。

| 服务 | 本地访问方式 |
|---|---|
| LiveKit | `ws://127.0.0.1:7880`，媒体端口为 `7881/TCP` 和 `7882/UDP`。健康检查可访问 `http://127.0.0.1:7880/`。 |
| MySQL | `127.0.0.1:3306`，使用 `.env` 中的应用账号登录 `voxagent` 数据库。 |
| Redis | Compose 网络内使用 `redis:6379`。 |

`.env.example` 中的值供本机开发使用。自定义 LiveKit Key 和 Secret 时可使用字母、数字、短横线和下划线，Secret 至少 32 个字符。MySQL 的数据库和账号在空数据卷首次启动时初始化，已有数据卷的账号和密码需要在 MySQL 中更新。

使用 JDK 17 和 Maven 运行 `make call-control` 可启动通话控制服务。多实例配置和接口验证步骤见 [通话控制服务使用指南](apps/call-control/README.md#本地启动)。

使用 Python 3.11+ 和 `uv` 运行 `make voice-agent` 可启动实时语音对话代理。多供应商配置与本地调试步骤见 [实时语音对话代理使用指南](apps/voice-agent/README.md)。

## 仓库结构

`apps/` 下按业务限界上下文（DDD）命名划分服务模块：

- [通话控制服务](apps/call-control/README.md)（`call-control`）管理外呼会话用例、话术配置下发和 Token 签发，按 DDD 四层组织。
- [实时语音对话代理](apps/voice-agent/README.md)（`voice-agent`）负责房间自动接入与实时语音对话管道。
- [拨号与字幕控制台](apps/dialer-console/README.md)（`dialer-console`）提供模拟拨号、通话控制与实时双向字幕界面。
- [LiveKit 配置](infra/livekit/livekit.yaml) 定义本地实时媒体服务。
