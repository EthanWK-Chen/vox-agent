# Milestone 1 架构概览（L1 全双工基础通话）

## 一、系统边界与模块拓扑

VoxAgent Milestone 1（`v0.1`）聚焦于打通**低延迟全双工外呼语音对话闭环**。系统按 DDD 限界上下文划分为三个业务应用模块与一层基础运行设施：

| 模块路径 | 业务限界上下文 | 核心职责 | 拟选技术栈 |
|---|---|---|---|
| `apps/dialer-console` | 拨号与字幕控制台 | 发起模拟外呼、采集麦克风音频、静音/挂断控制、渲染双向流式字幕 | TypeScript + Vite + React（或轻量原生/Vue） + `livekit-client` |
| `apps/call-control` | 通话控制服务 | 管理通话会话聚合与状态机、创建 LiveKit 房间并写入话术 Metadata、签发客户端鉴权 Token | Java 17 + Spring Boot 3.3 + MyBatis-Plus + Flyway + `livekit-server` SDK |
| `apps/voice-agent` | 实时语音对话代理 | 监听房间任务自动入房、解析话术配置、执行 `VAD → 流式 ASR → LLM → 流式 TTS` 全双工管道与打断处理 | Python 3.11+ + `livekit-agents` + 流式语音/大模型插件 |
| `infra/` & `compose.yaml` | 本地实时与存储底座 | 提供 WebRTC SFU 媒体路由、房间协调与业务数据持久化 | LiveKit Server `v1.13` + Redis `7.4` + MySQL `8.4` |

---

## 二、端到端交互时序图

```mermaid
sequenceDiagram
    autonumber
    actor User as 测试用户
    participant Console as dialer-console<br/>(浏览器端)
    participant Control as call-control<br/>(通话控制服务)
    participant LK as LiveKit Server<br/>(+ Redis)
    participant Agent as voice-agent<br/>(实时语音代理)

    User->>Console: 点击“模拟外呼”
    Console->>Control: POST /api/calls/start (携带场景/话术参数)
    Control->>Control: 创建 Call 领域对象并持久化初始状态
    Control->>LK: CreateRoom(roomName, metadata=话术JSON)
    Control->>Control: 签发呼叫方 JWT Token
    Control-->>Console: 返回 {callId, roomName, livekitUrl, token}

    Console->>LK: 连接 WebRTC 房间并发布麦克风音轨
    LK->>Agent: 触发 Job 派发通知 Agent Worker
    Agent->>LK: 自动加入房间，读取 Room Metadata 话术配置
    Agent-->>LK: 播报开场白（TTS 音频帧 + 实时字幕流）
    LK-->>Console: 播放 Agent 语音 & 展示 Agent 字幕

    loop 全双工对话与随时打断 (Barge-in)
        User->>Console: 说话
        Console->>LK: 上行 WebRTC 音频流
        LK->>Agent: 订阅用户音轨
        Agent->>Agent: VAD 检测语音 -> 流式 ASR 转写
        Agent-->>LK: 推送用户侧实时识别字幕 (中间态/最终态)
        LK-->>Console: 实时刷新用户字幕
        Agent->>Agent: LLM 流式生成回复 -> 流式 TTS 合成首包
        Agent-->>LK: 下行回复音轨 + Agent 实时字幕
        LK-->>Console: 播放回复语音 & 刷新 Agent 字幕
    end

    User->>Console: 点击“挂断”
    Console->>LK: Disconnect 离开房间
    LK->>Agent: 感知对端离开，清理管道并退出房间
```

---

## 三、“1 秒内语音对话”端到端延迟预算（L1 目标）

Milestone 1 目标是在用户说完一句话（尾点静音触发）到听到 Agent 回复首音（Voice-to-Voice TTFA）控制在 **$\le 1000\text{ms}$** 内：

| 链路阶段 | 目标耗时预算 | 关键优化手段 |
|---|---|---|
| **WebRTC 双向媒体传输** | `~30 - 60 ms` | 本地 UDP `7882` 直连 LiveKit SFU，Opus 低延迟帧 |
| **VAD 句尾端点判定（EOU）** | `~200 - 250 ms` | Silero VAD / Turn Detector 调优静音阈值，避免过长拖尾 |
| **流式 ASR 最终确认** | `~100 - 150 ms` | 采用边说边转写的 WebSocket 流式 ASR，句尾仅需增量收敛 |
| **LLM 首 Token 延迟（TTFT）** | `~250 - 350 ms` | 选用低延迟流式模型，按标点/短句切分流式送入 TTS |
| **流式 TTS 首包音频合成** | `~150 - 200 ms` | WebSocket 流式 TTS，无需等待整句生成完毕即刻推流 |
| **合计端到端响应延迟** | **`~730 - 1010 ms`** | `voice-agent` 需在终端打印上述各阶段时间戳用于量化验收 |
