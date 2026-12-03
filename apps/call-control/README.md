# 通话控制服务（call-control）

负责外呼会话生命周期控制、签发 LiveKit 房间鉴权 Token 以及下发话术配置。Issue #2 将落地 `POST /api/calls/start` 接口（技术栈：Java / Spring Boot）。

模块内部严格遵循以下 DDD 四层架构约定：

| 包（层） | 职责 |
|---|---|
| `interfaces` | 接收外部 HTTP 请求，完成 DTO 与领域参数的转换，调用应用用例。 |
| `application` | 编排发起通话、结束通话等业务用例，定义领域所需的外部端口（Port）。 |
| `domain` | 定义通话聚合根（`Call`）、通话状态机与状态流转规则。领域层不依赖 Spring、LiveKit SDK 及具体存储实现。 |
| `infrastructure` | 实现外部端口适配器，包括 LiveKit Server SDK 调用、MySQL 与 Redis 持久化等。 |

> 仓库根目录的 `infra/` 负责本地容器化运行环境编排；本模块内的 `infrastructure` 包负责业务代码对外部基础设施的技术适配。
