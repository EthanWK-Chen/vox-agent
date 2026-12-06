# Issue #4 模块规约：拨号与字幕控制台（`dialer-console`）

- **对应里程碑**：[`../milestones.md`](../milestones.md) — Issue #4 (`mod:dialer-console`, `P0-blocker`)
- **开发分支**：`dialer-console-dev`
- **关联契约**：[`./m1-contracts.md`](./m1-contracts.md)（第一节 HTTP 接口契约 & 第三节 实时双向字幕契约）
- **当前状态**：⏳ 待实施

---

## 一、目标与范围

### 核心目标
在 `apps/dialer-console` 下构建极简、高响应的网页模拟外呼与实时字幕面板，串联 `call-control`、`LiveKit` 与 `voice-agent`，完成 Milestone 1 端到端全双工通话闭环。

---

## 二、编码前待确认项

- [ ] **前端技术栈**：推荐 `Vite + React + TypeScript + livekit-client`（或保持极简无重型 UI 库），包管理器使用 `pnpm` 或 `npm`。
- [ ] **本地开发端口与代理**：默认运行在 `http://127.0.0.1:5173`，通过 Vite Server Proxy 将 `/api` 转发至 `http://127.0.0.1:8080`（避免跨域配置繁琐）。

---

## 三、页面交互与状态机规约

### 1. 通话 UI 状态机

```mermaid
stateDiagram-v2
    [*] --> Idle: 初始加载
    Idle --> Connecting: 点击“模拟外呼”<br/>(请求 /api/calls/start + 连接 LiveKit + 请求麦克风)
    Connecting --> InCall: 入房成功且麦克风就绪
    Connecting --> Error: 接口报错 / 麦克风权限拒绝 / LiveKit 连接失败
    InCall --> InCall: 切换“静音 / 取消静音” & 实时刷新双向字幕
    InCall --> Ended: 点击“挂断”或房间关闭
    Ended --> Connecting: 点击“重新呼叫”
    Error --> Connecting: 点击“重试”
```

### 2. 核心功能模块
1. **外呼配置与控制区**：
   - 可选折叠/展开的话术快捷输入框（允许测试时临时微调 `openingGreeting` 或 `systemPrompt`，留空则走服务端默认）。
   - 核心操作按钮：**模拟外呼**（`Idle`/`Ended`/`Error` 态可用）、**静音 / 取消静音**（`InCall` 态可用）、**挂断**（`Connecting`/`InCall` 态可用，挂断时务必停止本地麦克风 Track 并断开 Room 连接）。
   - 通话状态指示徽标（空闲 / 呼叫连接中 / 通话中 + 计时器 / 已挂断 / 异常提示）。
2. **实时双向字幕面板**：
   - 按 [`m1-contracts.md`](./m1-contracts.md) 第三节监听 LiveKit 字幕事件。
   - 区分 **用户（右侧气泡）** 与 **AI 语音助手（左侧气泡）**。
   - 同一 `segment.id` 的流式更新原地刷新文本（未定稿态显示轻微呼吸/输入态，定稿后固定），新消息到来时自动平滑滚动到底部。
3. **远端音频播放保障**：
   - 处理现代浏览器自动播放策略（Autoplay Policy）：在用户点击“模拟外呼”手势上下文中调用 `room.startAudio()`，确保 Agent 开场白不会被浏览器静音拦截。

---

## 四、Milestone 1 端到端联调验收清单（Final Checklist）

### 单模块验收
- [ ] 麦克风未授权或 `call-control` 未启动时，界面展示明确的中文错误原因，无白屏崩溃。
- [ ] 点击“静音”后本地麦克风上行停止（Agent 不再收到语音），点击“取消静音”立即恢复。
- [ ] 点击“挂断”后立即释放浏览器麦克风占用指示灯并断开 WebRTC 连接。

### 全系统端到端（E2E）验收
- [ ] 依次启动 `make dev`、`call-control`、`voice-agent`、`dialer-console`。
- [ ] 点击“模拟外呼”，浏览器顺利入房并清晰听到 Agent 播报开场问候语，字幕面板同步流式展示开场白。
- [ ] 进行至少 3 轮双向语音问答，语音清晰无回声，双向实时字幕原地流式刷新无重复刷屏，感知响应延迟在 **1 秒内**。
- [ ] 在 Agent 说话中途开口打断，Agent 立即停止当前播报并响应新问题。
- [ ] 更新根 `README.md` 与 `apps/dialer-console/README.md`，补充四端联调一键/分步启动说明，并更新 `.gitignore`（忽略 `node_modules/`、`dist/`）。
