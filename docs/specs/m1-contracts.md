# Milestone 1 跨模块核心契约（SDD Single Source of Truth）

> **重要说明**：本文件定义 `call-control`（Issue #2）、`voice-agent`（Issue #3）与 `dialer-console`（Issue #4）之间的共享接口与数据格式。跨端字段调整须先同步更新本文件。

---

## 一、HTTP 接口契约（`dialer-console` ↔ `call-control`）

### 发起外呼会话：`POST /api/calls/start`

- **默认本地地址**：`http://127.0.0.1:8080/api/calls/start`
- **Content-Type**：`application/json`

#### 请求体（可选，字段缺省或空白时由 `call-control` 填充默认话术）

```json
{
  "systemPrompt": "你是一名礼貌高效的智能外呼客服，请用简洁自然的口语与用户交流。",
  "greeting": "您好，我是智能语音助手，请问现在方便通话吗？",
  "voice": "longyingmu_v3"
}
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `systemPrompt` | `string` | 否 | 系统提示词；未传或空白时使用服务端默认提示词 |
| `greeting` | `string` | 否 | Agent 入房后的开场问候语；未传时使用服务端默认问候语 |
| `voice` | `string` | 否 | TTS 音色标识（最长 128 字符）；未传或空白时由 `voice-agent` 使用环境变量或供应商默认音色 |

#### 响应体（`200 OK`）

```json
{
  "roomName": "call-253950100684800000",
  "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "livekitUrl": "ws://127.0.0.1:7880"
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `roomName` | `string` | LiveKit 房间号（如 `call-<唯一标识>`） |
| `token` | `string` | 前端加入该房间的 LiveKit 鉴权 JWT Token |
| `livekitUrl` | `string` | 前端连接的 LiveKit WebSocket 地址 |

---

## 二、LiveKit 房间、身份与 Room Metadata 契约（`call-control` ↔ `voice-agent`）

### 1. 参与者身份约定
- **前端呼叫方身份（`dialer-console`）**：以 `caller-` 开头（如 `caller-<唯一标识>`），便于前端区分发言角色。
- **前端 Token 授权（VideoGrants）**：绑定目标 `roomName`，开启 `roomJoin`、`canPublish`、`canSubscribe`、`canPublishData`。

### 2. Room Metadata JSON 格式（`call-control` 写入，`voice-agent` 读取）
采用极简扁平 JSON 字符串写入 LiveKit Room 的 `metadata` 字段：

```json
{
  "systemPrompt": "你是一名礼貌高效的智能外呼客服，请用简洁自然的口语与用户交流。",
  "greeting": "您好，我是智能语音助手，请问现在方便通话吗？",
  "voice": "longyingmu_v3"
}
```

- **可选字段约定**：`voice` 未指定时可为 `null` 或省略，此时 `voice-agent` 使用自身配置的默认音色。
- **读取容错约定**：若 `room.metadata` 为空或非合法 JSON，`voice-agent` 记录告警日志并回退使用内置默认话术，不中断入房。

---

## 三、实时双向字幕协议契约（`voice-agent` ↔ `LiveKit` ↔ `dialer-console`）

- 采用 LiveKit 原生实时字幕通道（`lk.transcription`）：
  - `voice-agent` 开启会话级 Transcription 同步（自动推送用户流式 ASR 文本与 Agent 流式播报文本）。
  - `dialer-console` 订阅房间字幕事件，按 `participant.identity` 是否以 `caller-` 开头区分“用户”与“AI 语音助手”，并按 `segment.id` 原地刷新流式字幕片段。
