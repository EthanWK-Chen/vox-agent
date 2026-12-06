# Milestone 1: v0.1 - L1 全双工基础通话（第 1–2 周）

**里程碑目标**：拉通 `dialer-console`（浏览器） ↔ `LiveKit` ↔ `voice-agent`（实时语音管道） ↔ `call-control`（通话控制与 Token 服务），实现 **1 秒内**基础语音对话。

---

## 开发节点（Issues）

### ✅ Issue #1 `[infra]` 初始化 Monorepo 目录结构与 Docker Compose 基础环境，DDD 架构
- **模块标签**：`mod:infra` | **优先级**：`P0-blocker` | **开发分支**：`infra-dev` | **状态**：已完成
- **关联规约**：[`specs/issue-1-infra.md`](./specs/issue-1-infra.md)
- **验收标准**：一条 `make dev` 命令能拉起 LiveKit Server、Redis、MySQL。

---

### ✅ Issue #2 `[call-control]` 搭建 Spring Boot 控制面并实现 LiveKit Room Token 签发接口
- **模块标签**：`mod:call-control` | **优先级**：`P0-blocker` | **开发分支**：`call-control-dev` | **状态**：已完成
- **关联规约**：[`specs/issue-2-call-control.md`](./specs/issue-2-call-control.md)、[`specs/m1-contracts.md`](./specs/m1-contracts.md)
- **验收标准**：提供 `POST /api/calls/start` 接口，返回房间号与前端鉴权 Token，并把话术配置写入 Room Metadata。

---

### ✅ Issue #3 `[voice-agent]` 接入 LiveKit Agents 跑通 VAD + 流式 ASR + LLM + 流式 TTS 链路
- **模块标签**：`mod:voice-agent` | **优先级**：`P0-blocker` | **开发分支**：`voice-agent-dev` | **状态**：已完成
- **关联规约**：[`specs/issue-3-voice-agent.md`](./specs/issue-3-voice-agent.md)、[`specs/m1-contracts.md`](./specs/m1-contracts.md)
- **验收标准**：Agent 自动加入房间，用户说话后能流式合成语音回复，终端打印各环节基础日志。

---

### ⏳ Issue #4 `[dialer-console]` 开发极简网页拨号盘与实时字幕面板
- **模块标签**：`mod:dialer-console` | **优先级**：`P0-blocker` | **建议分支**：`dialer-console-dev` | **状态**：待开发
- **关联规约**：[`specs/issue-4-dialer-console.md`](./specs/issue-4-dialer-console.md)、[`specs/m1-contracts.md`](./specs/m1-contracts.md)
- **验收标准**：点击“模拟外呼”连接麦克风，支持挂断、静音，并实时展示双向对话字幕。
