# Issue #2 模块规约：通话控制服务（`call-control`）

- **对应里程碑**：[`../milestones.md`](../milestones.md) — Issue #2 (`mod:call-control`, `P0-blocker`)
- **开发分支**：`call-control-dev`
- **关联契约**：[`./m1-contracts.md`](./m1-contracts.md)
- **架构与开发方案（How）**：[`../architecture/issue-2-call-control.md`](../architecture/issue-2-call-control.md)
- **当前状态**：✅ 已实现，本机联调通过

---

## 一、目标与验收标准（以 Milestones 为准）

### 里程碑验收标准
> 提供 `POST /api/calls/start` 接口，返回房间号与前端鉴权 Token，并把话术配置写入 LiveKit Room Metadata。

### 本节点交付范围
1. 在 `apps/call-control` 下初始化基于 DDD 四层结构的 Spring Boot 工程。
2. 实现 `POST /api/calls/start`：生成房间号、调用 LiveKit Server 创建房间并写入话术 Metadata、签发前端入房 Token、将本次通话基础记录存入 MySQL，并返回连接凭证。

> **本机环境说明**：本机已安装 `JDK 17`（`C:\Program Files\Java\jdk-17`）与 `Maven 3.9.6`，构建与运行时将 `JAVA_HOME` 指向该 JDK 17 目录即可（当前系统默认 `JAVA_HOME` 为 1.8）。

---

## 二、已确认技术选型（Java 17 配套版本）

| 维度 | 选型与配套版本 | 说明 |
|---|---|---|
| **语言与构建** | Java `17` + Maven `3.9.6` | 直接使用本机已有环境，无需安装新 JDK |
| **应用框架** | Spring Boot `3.3.x`（`spring-boot-starter-web`） | Spring Boot 3 官方基线即为 Java 17，默认监听 `8080` 端口并开启本地 CORS |
| **LiveKit 服务端** | `io.livekit:livekit-server`（`0.8.x`） | 兼容 Java 17；`RoomServiceClient` 建房写 Metadata，`AccessToken` 签发 JWT |
| **数据持久化** | `mybatis-plus-spring-boot3-starter`（`3.5.7+`） + `mysql-connector-j` | 必须使用 `-spring-boot3-starter` 适配 Spring Boot 3 / Jakarta；兼容容器 MySQL `8.4` |
| **数据库迁移** | `flyway-core` + `flyway-mysql`（由 Spring Boot 3.3 BOM 托管版本） | Spring Boot 3 搭配 MySQL 8.4 需同时引入 `flyway-mysql` 模块，自动执行 `db/migration/V1__init_call_record.sql` |

---

## 三、接口、Metadata 与数据表规约

### 1. `POST /api/calls/start`

- **请求体**（`application/json`，请求体可为空或省略任意字段；缺省/空白时由服务端填充默认话术）：
  ```json
  {
    "systemPrompt": "你是一名礼貌高效的智能外呼客服，请用简洁自然的口语与用户交流。",
    "greeting": "您好，我是智能语音助手，请问现在方便通话吗？"
  }
  ```
- **响应体**（`200 OK`）：
  ```json
  {
    "roomName": "call-253950100684800000",
    "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
    "livekitUrl": "ws://127.0.0.1:7880"
  }
  ```

### 2. LiveKit Room 创建与 Token 签发规则

- **Room Metadata**（创建房间时写入扁平 JSON 字符串，供 `voice-agent` 读取）：
  ```json
  {
    "systemPrompt": "你是一名礼貌高效的智能外呼客服，请用简洁自然的口语与用户交流。",
    "greeting": "您好，我是智能语音助手，请问现在方便通话吗？"
  }
  ```
- **会话标识与前端鉴权 Token**：房间号 `call-<雪花 ID>` 与呼叫方身份 `caller-<雪花 ID>` 使用同一个十进制标识。Token 授予呼叫方加入目标房间的基础权限（`roomJoin`、`canPublish`、`canSubscribe`、`canPublishData`）。

### 3. MySQL 最简通话记录表（Flyway `V1`）

仅保存当前节点实际产生的核心数据，不预设未使用的状态流转字段：

```sql
CREATE TABLE IF NOT EXISTS call_record (
    id            BIGINT PRIMARY KEY AUTO_INCREMENT,
    room_name     VARCHAR(64)  NOT NULL UNIQUE,
    system_prompt TEXT         NOT NULL,
    greeting      VARCHAR(500) NOT NULL,
    created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
);
```

---

## 四、DDD 四层职责约束（不锁定具体类名）

根包名采用 `callcontrol`，各层遵循单向依赖原则。

| 分层包 | 职责边界 | 依赖约束 |
|---|---|---|
| `interfaces` | 暴露 `POST /api/calls/start` 控制器，处理请求/响应 DTO 映射。 | 仅调用 `application` 层用例。 |
| `application` | 编排“发起通话”流程：构建领域对象 $\rightarrow$ 调 LiveKit 端口建房写 Metadata 并签 Token $\rightarrow$ 调仓储端口落库。 | 依赖 `domain` 层，定义外部端口（Port）接口。 |
| `domain` | 维护通话与话术领域模型及默认话术回退规则。 | **纯 Java 实现**，不依赖 Spring、MyBatis-Plus、LiveKit SDK。 |
| `infrastructure` | 实现 LiveKit 房间/Token 适配器与 MyBatis-Plus 仓储适配器，管理外部配置。 | 实现 `application`/`domain` 定义的端口接口。 |

---

## 五、验收检查清单

- [x] 启动基础环境（`make dev`）与 `call-control` 服务，Flyway 自动完成 `call_record` 建表且应用无报错启动。
- [x] 调用 `POST /api/calls/start`（分别验证“不传参数用默认话术”与“传入自定义 `systemPrompt` / `greeting`”两种情况），接口返回 `200` 且包含有效的 `roomName`、`token`（及 `livekitUrl`）。
- [x] 验证 LiveKit Server 中对应 `roomName` 已创建，且房间 `metadata` 中准确写入了本次话术配置 JSON。
- [x] 验证返回的 `token` 解码（或客户端连接测试）具备加入该 `roomName` 的有效授权，且 MySQL `call_record` 表已写入对应记录。
