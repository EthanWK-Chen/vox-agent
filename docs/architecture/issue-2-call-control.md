# Issue #2 架构与开发方案：通话控制服务（`call-control`）

- **关联规约（What）**：[`../specs/issue-2-call-control.md`](../specs/issue-2-call-control.md)
- **关联契约**：[`../specs/m1-contracts.md`](../specs/m1-contracts.md)
- **开发分支**：`call-control-dev`

本文档针对 Issue #2 给出具体的工程结构、组件交互、配置衔接、已知技术坑点及分步实施顺序。

---

## 一、DDD 四层组件结构与交互设计

### 1. 分层依赖与数据流图

```mermaid
flowchart TD
    subgraph interfaces["interfaces 层 (HTTP 接入)"]
        Ctrl["CallController<br/>POST /api/calls/start"]
        DTO["StartCallRequest / StartCallResponse"]
        Cors["WebCorsConfig"]
    end

    subgraph application["application 层 (用例编排)"]
        UC["StartCallService (UseCase)"]
        MediaPort["<<interface>><br/>MediaRoomPort"]
        RepoPort["<<interface>><br/>CallRecordRepository"]
    end

    subgraph domain["domain 层 (纯 Java 领域核心)"]
        Model["CallSession / CallScript<br/>(默认话术回退 & 房间命名规则)"]
    end

    subgraph infrastructure["infrastructure 层 (外部技术适配)"]
        LKAdapter["LiveKitMediaRoomAdapter<br/>(RoomServiceClient + AccessToken)"]
        MPAdapter["MyBatisCallRecordRepository<br/>(CallRecordPO + CallRecordMapper)"]
        Props["LiveKitProperties"]
    end

    Ctrl --> DTO
    Ctrl --> UC
    UC --> Model
    UC --> MediaPort
    UC --> RepoPort
    LKAdapter -.->|实现| MediaPort
    MPAdapter -.->|实现| RepoPort
    LKAdapter --> Props
```

### 2. `POST /api/calls/start` 执行时序设计

> **一致性顺序考量**：先调用 LiveKit 创建房间写入 Metadata，成功后再写入 MySQL `call_record`。这样当本地 LiveKit 未启动或异常时，请求直接失败返回，不会在数据库中留下无效房间脏数据。

```mermaid
sequenceDiagram
    autonumber
    participant Client as 调用方 (dialer-console / curl)
    participant Ctrl as interfaces: CallController
    participant UC as application: StartCallService
    participant Dom as domain: CallSession / CallScript
    participant LK as infrastructure: LiveKitAdapter
    participant DB as infrastructure: MyBatisRepository (MySQL)

    Client->>Ctrl: POST /api/calls/start (可选 JSON Body)
    Ctrl->>UC: 传入 systemPrompt, greeting (可为 null)
    UC->>Dom: 创建会话：生成 roomName(call-xxx) + 归一化话术(空值回退默认)
    UC->>LK: createRoomAndIssueToken(roomName, callerIdentity, script)
    LK->>LK: 序列化 {systemPrompt, greeting} 为 JSON
    LK->>LK: RoomServiceClient.createRoom(..., metadata).execute()
    LK->>LK: AccessToken 签发 JWT (RoomJoin + Publish/Subscribe/Data)
    LK-->>UC: 返回 {token, livekitWsUrl}
    UC->>DB: save(CallSession) -> INSERT INTO call_record
    UC-->>Ctrl: 返回房间凭证结果
    Ctrl-->>Client: 200 OK {roomName, token, livekitUrl}
```

---

## 二、工程目录与 Maven 依赖方案

### 1. 模块目录结构

```text
apps/call-control/
├── pom.xml
├── README.md
└── src/
    ├── main/
    │   ├── java/callcontrol/
    │   │   ├── CallControlApplication.java
    │   │   ├── interfaces/        # Controller、Request/Response DTO、CORS 配置
    │   │   ├── application/       # 用例编排服务、MediaRoomPort、CallRecordRepository
    │   │   ├── domain/            # 通话与话术领域模型（零框架/SDK 依赖）
    │   │   └── infrastructure/    # LiveKit 适配实现、MyBatis-Plus PO/Mapper/仓储实现、配置类
    │   └── resources/
    │       ├── application.yml
    │       └── db/migration/
    │           └── V1__init_call_record.sql
    └── test/
        └── java/callcontrol/
            └── ...                # 领域逻辑与用例编排测试
```

### 2. Maven 关键依赖选型（Java 17 基线）

| 依赖坐标 | 版本策略 | 用途说明 |
|---|---|---|
| `org.springframework.boot:spring-boot-starter-parent` | `3.3.5`（Java `17`） | 统一管理 Spring、Jackson、Flyway、MySQL 驱动版本 |
| `org.springframework.boot:spring-boot-starter-web` | Parent 托管 | 提供 REST 接口与内置 Tomcat（`8080`） |
| `io.livekit:livekit-server` | `0.8.5`（或最新 `0.x` 稳定版） | LiveKit 服务端房间管理与 Token 签发 |
| `com.baomidou:mybatis-plus-spring-boot3-starter` | `3.5.10+` | Spring Boot 3 专用 Starter，用于 `infrastructure` 层操作 `call_record` |
| `com.mysql:mysql-connector-j` | Parent 托管 (`runtime`) | 连接本地容器 MySQL `8.4` |
| `org.flywaydb:flyway-core` + `org.flywaydb:flyway-mysql` | Parent 托管 | 启动时自动执行 `V1__init_call_record.sql` |
| `org.springframework.boot:spring-boot-starter-test` | Parent 托管 (`test`) | JUnit 5 + Mockito 单元测试与切片测试 |

---

## 三、配置文件与根 `.env` 对接方案

`application.yml` 直接兼容根目录 `.env` 环境变量名，同时内置与 `.env.example` 一致的本地开发默认值（方便 IDE 直接启动或命令行启动）：

```yaml
server:
  port: ${SERVER_PORT:8080}

spring:
  application:
    name: call-control
  datasource:
    url: jdbc:mysql://${MYSQL_HOST:127.0.0.1}:${MYSQL_PORT:3306}/${MYSQL_DATABASE:voxagent}?useUnicode=true&characterEncoding=utf8&serverTimezone=UTC&allowPublicKeyRetrieval=true&useSSL=false
    username: ${MYSQL_USER:voxagent}
    password: ${MYSQL_PASSWORD:voxagent-local-app-password}
  flyway:
    enabled: true
    locations: classpath:db/migration

livekit:
  api-url: ${LIVEKIT_API_URL:http://127.0.0.1:7880}
  ws-url: ${LIVEKIT_WS_URL:ws://127.0.0.1:7880}
  api-key: ${LIVEKIT_API_KEY:voxagent-dev}
  api-secret: ${LIVEKIT_API_SECRET:voxagent-local-development-secret-only}
```

---

## 四、关键实现细节与避坑指南

1. **区分 LiveKit 的 `http://` 管理地址与 `ws://` 客户端地址**
   - `io.livekit:livekit-server` 的 `RoomServiceClient.createClient(host, key, secret)` 底层基于 Retrofit/OkHttp，**`host` 必须传 `http://127.0.0.1:7880`**（传入 `ws://` 会直接抛 `IllegalArgumentException`）。
   - 而接口响应返回给前端 `dialer-console` 的 `livekitUrl` 字段必须返回 **`ws://127.0.0.1:7880`**。因此配置中拆分为 `livekit.api-url` 与 `livekit.ws-url`。
2. **Java 调用 `RoomServiceClient.createRoom` 写入 Metadata 的重载形式**
   - 该 SDK 由 Kotlin 编写并使用 `@JvmOverloads` 生成重载，`metadata` 位于第 5 个参数。Java 中调用方式为：
     ```java
     Response<LivekitModels.Room> response = roomServiceClient
             .createRoom(roomName, null, null, null, metadataJson)
             .execute();
     ```
   - 必须检查 `response.isSuccessful()`，当返回非 2xx 或抛出 `IOException` 时向上抛出明确的运行时异常，避免静默忽略建房失败。
3. **兼容空请求体调用**
   - 控制器方法参数声明为 `@RequestBody(required = false) StartCallRequest request`。无论是 `curl -X POST .../api/calls/start`（无 Body）还是传 `{}`，均能平滑回退使用默认 `systemPrompt` 与 `greeting`。
4. **本机 Maven 构建时的 JDK 17 切换**
   - 本机系统默认 `JAVA_HOME` 指向 `jdk1.8.0_333`。在 PowerShell 中执行 Maven 编译/测试/启动时，先切换当前会话环境变量：
     ```powershell
     $env:JAVA_HOME = "C:\Program Files\Java\jdk-17"
     $env:Path = "$env:JAVA_HOME\bin;$env:Path"
     mvn -f apps/call-control/pom.xml test
     ```
5. **MySQL 8.4 连接参数**
   - 本地 Docker MySQL `8.4` 默认采用 `caching_sha2_password` 认证插件且未开启 TLS，JDBC URL 中需包含 `allowPublicKeyRetrieval=true&useSSL=false`，避免首次连接报 `Public Key Retrieval is not allowed`。

---

## 五、分步开发推进计划

| 步骤 | 工作内容 | 阶段产出与验证点 |
|---|---|---|
| **Step 1：分支与骨架初始化** | 从主干切出 `call-control-dev` 分支；更新 `.gitignore`（忽略 `target/` 与 IDE 目录）；创建 `pom.xml`、`application.yml` 与 `V1__init_call_record.sql`。 | `mvn compile` 编译通过。 |
| **Step 2：领域层（`domain`）实现** | 用雪花 ID 生成房间号 `call-<雪花 ID>` 和呼叫方身份 `caller-<雪花 ID>`，实现 `systemPrompt` 和 `greeting` 空值回退，编写纯 Java 单元测试。 | `domain` 包零外部依赖，单测通过。 |
| **Step 3：应用层与基础设施层实现** | 在 `application` 定义 `MediaRoomPort`、`CallRecordRepository` 与发起通话用例；在 `infrastructure` 实现 LiveKit 建房签 Token 适配器与 MyBatis-Plus 仓储适配器。 | 用例编排测试（Mock 端口）通过。 |
| **Step 4：接口层与 CORS 实现** | 在 `interfaces` 实现 `POST /api/calls/start` 控制器与本地开发 CORS 放行配置。 | `mvn package` 打包成功。 |
| **Step 5：本机联调与里程碑验收** | 确保 `make dev` 运行中 $\rightarrow$ 启动 `call-control` 验证 Flyway 自动建表 $\rightarrow$ 分别用空参数和自定义话术请求 `POST /api/calls/start` $\rightarrow$ 核查返回的 `roomName`/`token`、LiveKit 实际房间 `metadata` 以及 MySQL `call_record` 表记录；同步更新 `apps/call-control/README.md`。 | 全部满足 Issue #2 规约验收清单。 |
