# Issue #3 模块规约：实时语音对话代理（`voice-agent`）

- **对应里程碑**：[`../milestones.md`](../milestones.md) — Issue #3 (`mod:voice-agent`, `P0-blocker`)
- **开发分支**：`voice-agent-dev`
- **关联契约**：[`./m1-contracts.md`](./m1-contracts.md)（第二节 Room Metadata 契约 & 第三节 实时双向字幕契约）
- **当前状态**：✅ 已实施（默认阿里云百炼 DashScope 方案，支持多供应商与按房间自定义音色）

---

## 一、目标与范围

### 核心目标
在 `apps/voice-agent` 下基于 `livekit-agents` 构建实时语音对话 Worker，监听新房间自动入房，解析 Room Metadata 中的外呼话术，跑通 **VAD + 流式 ASR + LLM + 流式 TTS** 全双工语音链路，支持用户随时打断（Barge-in），并将双向实时字幕同步至房间、在终端输出各阶段耗时日志。

---

## 二、编码前待确认项（模型与供应商选型）

为达成 **1 秒内**端到端语音回复目标，动工前需确定以下组件并补入 `.env.example`：
- [x] **包与虚拟环境管理**：推荐使用 `uv`（`pyproject.toml` + `uv.lock`）。
- [x] **VAD 组件**：`livekit-plugins-silero`（本地 CPU 推理）。
- [x] **流式 ASR 供应商**：（例如 Deepgram / 阿里云百炼 Paraformer / 火山引擎豆包流式 ASR 等低延迟中文流式服务）。
- [x] **LLM 供应商**：（例如兼容 OpenAI 接口的低延迟流式模型 DeepSeek / Qwen-Turbo / Doubao / GPT-4o-mini）。
- [x] **流式 TTS 供应商**：（例如火山引擎流式 TTS / 阿里云 CosyVoice / Cartesia / ElevenLabs 等支持首包快速流式合成的引擎）。

---

## 三、模块结构与核心行为规约

```text
apps/voice-agent/
├── pyproject.toml
├── README.md
└── src/
    └── voice_agent/
        ├── main.py              # Worker 启动入口（cli.run_app）
        ├── entrypoint.py        # 房间接入生命周期、音频订阅与会话启动
        ├── metadata_parser.py   # 解析并校验 Room Metadata，提供容错默认话术
        ├── pipeline_factory.py  # 组装 VAD + ASR + LLM + TTS 与打断参数
        └── telemetry.py         # 订阅各阶段事件并打印结构化延迟日志
```

### 关键业务与工程约束
1. **自动入房与 Metadata 解析**：
   - Agent 入房后立即读取 `ctx.room.metadata`，按 [`m1-contracts.md`](./m1-contracts.md) 第二节解析 `systemPrompt` 与 `greeting`。
   - 若 `metadata` 为空或字段缺失，记录 `WARN` 日志并回退默认话术，保证单模块独立调试时也能正常对话。
2. **开场白主动播报**：
   - 若 `greeting` 非空，连接就绪后主动调用 `session.say(greeting, allow_interruptions=True)` 发起首句问候。
3. **打断（Barge-in）与实时字幕**：
   - 开启允许用户说话打断 Agent 当前播报。
   - 确保开启实时转录（Transcription）转发，使前端可通过 `lk.transcription` 收到用户识别文本与 Agent 播报文本。
4. **可观测日志输出（验收刚需）**：
   - 终端清晰打印：`房间加入`、`Metadata 解析结果`、`用户语音开始/结束`、`ASR 识别文本与耗时`、`LLM 首字耗时 (TTFT)`、`TTS 首帧耗时 (TTFB)` 及 `端到端总响应耗时`。

---

## 四、验收检查清单（Acceptance Criteria）

- [x] 执行启动命令后，`voice-agent` 成功注册到本机 `ws://127.0.0.1:7880` LiveKit Server。
- [x] 当呼叫端进入房间后，Agent 在 `1s` 内自动入房并播报 `openingGreeting`。
- [x] 用户对着麦克风说话后，Agent 流式合成语音回复，常规短句端到端响应延迟稳定在 `~1s` 左右；用户中途插话可立即打断 Agent 播报。
- [x] 终端完整输出 `VAD / ASR / LLM / TTS` 各环节基础日志与关键延迟指标。
- [x] `metadata_parser` 具备单元测试（覆盖正常 JSON、空字符串、损坏 JSON 三种情况）。
- [x] 更新 `apps/voice-agent/README.md`、`.env.example` 与 `.gitignore`（补充 `.venv/`、`__pycache__/` 等）。
