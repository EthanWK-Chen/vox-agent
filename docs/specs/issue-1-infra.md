# Issue #1 规约与实现记录：基础环境与 DDD 目录初始化

- **对应里程碑**：[`../milestones.md`](../milestones.md) — Issue #1 (`mod:infra`, `P0-blocker`)
- **开发分支**：`infra-dev`
- **当前状态**：✅ 已完成（由原 `milestone-1/issue-1-plan.md` 迁移并对齐 DDD 业务命名）
- **验收目标**：在仓库根目录执行一条 `make dev` 命令，拉起并就绪 **LiveKit Server、Redis、MySQL** 三个基础服务，并确立遵循 DDD 业务命名的 Monorepo 结构。

---

## 一、前期方案可行性评估与修正记录

### 总体结论
核心架构与范围控制可行，能够满足 Issue #1 的验收标准；针对 **Windows 本地环境**、**LiveKit 容器配置细节** 以及 **DDD 模块命名原则**，落地了以下关键修正：

| 评估项 | 初始设想 | 风险/问题判断 | 最终修正方案 |
|---|---|---|---|
| **1. Monorepo + DDD 业务边界** | 早期按技术栈命名为 `java-control`、`python-agent`、`web`；Issue #1 先用目录说明记录 DDD 约定 | 技术栈前缀暴露实现细节，违背 DDD 按限界上下文（业务语义）命名的原则；且 Git 不跟踪空目录 | 统一改为业务领域命名：`apps/{call-control,voice-agent,dialer-console}`，各目录下放置 `README.md` 定义职责；新增 `.env.example`（将 `.env` 与 `/docs/` 纳入 `.gitignore`）。 |
| **2. `make dev` 验收环境** | 直接在 PowerShell 调用 `make` | Windows 默认无 `make.exe`（常安装在 WSL Ubuntu 22.04 中），且需依赖 Docker Desktop Linux 引擎 | 启动 Docker Desktop，支持本机 GNU Make 或通过 `wsl.exe -d Ubuntu-22.04 -- make dev` 调用，并在根 `README.md` 写明跨环境用法。 |
| **3. LiveKit 健康检查** | 请求 `http://127.0.0.1:7880/` 使用 `curl` 探测 | `livekit/livekit-server` 基于 Alpine Linux，镜像内默认**不含 `curl`**，会导致 `healthcheck` 持续 `unhealthy`，阻塞 `docker compose up -d --wait` | 改用 Alpine 内置 BusyBox `wget`：`wget -qO- http://127.0.0.1:7880/ >/dev/null`。 |
| **4. LiveKit WebRTC 与 Windows Docker 网络** | 仅映射 `7880/TCP`、`7881/TCP`、`7882/UDP` | Windows Docker Desktop 桥接网络下，容器自动探测的内网 IP 无法被宿主机浏览器直连 | 在 `infra/livekit/livekit.yaml` 中显式配置 `rtc.tcp_port: 7881`、`rtc.udp_port: 7882`、`rtc.use_external_ip: false` 与 `rtc.node_ip: 127.0.0.1`，宿主机与容器端口 `1:1` 映射。 |

---

## 二、落地实现规约

### 1. 仓库目录结构

```text
VoxAgent/
├── apps/
│   ├── call-control/
│   │   └── README.md         # 通话控制服务职责与 DDD 四层约定（Issue #2 落地）
│   ├── voice-agent/
│   │   └── README.md         # 实时语音对话代理职责（Issue #3 落地）
│   └── dialer-console/
│       └── README.md         # 拨号与字幕控制台职责（Issue #4 落地）
├── infra/
│   └── livekit/
│       └── livekit.yaml      # LiveKit 本地配置（Redis 地址、RTC 端口与 node_ip）
├── docs/                     # 本地 SDD 规约与架构文档目录（.gitignore 忽略）
├── .env.example              # 本地环境变量模板（LiveKit Key/Secret、MySQL 账号密码）
├── .gitignore                # 忽略 /.env、/docs/ 及编译产物
├── compose.yaml              # Redis + MySQL + LiveKit 编排与健康检查
├── Makefile                  # dev / down / ps / logs 入口
└── README.md                 # 本地启动说明与仓库模块导航
```

### 2. `call-control` DDD 四层目录约定（为 Issue #2 预留）

Issue #1 仅在 `apps/call-control/README.md` 中约定结构，不在空工程中提前编写冗余代码：
- `interfaces`：HTTP 控制面接口（如后续 `POST /api/calls/start`）。
- `application`：应用用例编排（发起通话、结束通话等）。
- `domain`：通话聚合根、状态机与领域规则（与外部框架/SDK 解耦）。
- `infrastructure`：LiveKit SDK、MySQL/Redis 持久化适配器实现。

> 根目录 `infra/` 负责**运行环境与容器基础设施**；`call-control` 内的 `infrastructure` 负责**业务代码对外部系统的技术适配**。

### 3. Docker Compose 服务规格

| 服务名 | 镜像版本 | 宿主机端口映射 | 核心配置与依赖 | 健康检查 |
|---|---|---|---|---|
| `redis` | `redis:7.4-alpine` | 仅 Compose 内网 (`redis:6379`) | 为 LiveKit 提供协调与房间状态存储 | `redis-cli ping \| grep -qx PONG` |
| `mysql` | `mysql:8.4` | `127.0.0.1:3306:3306` | `mysql-data` 命名卷持久化；通过 `.env` 初始化 `voxagent` 库与应用账号 | 应用账号执行 `SELECT 1` |
| `livekit` | `livekit/livekit-server:v1.13.11` | `7880:7880/tcp`、`7881:7881/tcp`、`7882:7882/udp` | 挂载 `infra/livekit/livekit.yaml`；通过 `LIVEKIT_KEYS` 注入凭据；等待 `redis` 健康 | `wget -qO- http://127.0.0.1:7880/ >/dev/null` |

### 4. `Makefile` 统一入口

- `make dev`：`$(DOCKER) compose up -d --wait`，等待三个服务均 `healthy` 后返回。
- `make down`：`$(DOCKER) compose down`（保留 `mysql-data` 命名卷数据）。
- `make ps`：`$(DOCKER) compose ps`。
- `make logs`：`$(DOCKER) compose logs -f --tail=100`。

---

## 三、验收检查清单

- [x] **环境准备**：Docker Desktop Linux 引擎正常启动，支持本机或 WSL 调用 `make`。
- [x] **配置文件落地**：目录结构、`.env.example`、`infra/livekit/livekit.yaml`、`compose.yaml`、`Makefile` 均已就绪。
- [x] **首次启动验收**：执行 `make dev` 以退出码 `0` 返回，`redis`、`mysql`、`livekit` 均为 `healthy`。
- [x] **连通性校验**：请求 `http://127.0.0.1:7880/` 返回 HTTP `200`；宿主机连接 `127.0.0.1:3306` 可登录 `voxagent` 库。
- [x] **幂等性验收**：重复执行 `make dev` 无报错且容器状态稳定。
