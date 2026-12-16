# 实时语音对话代理模块规约（`voice-agent`）

- **模块路径**：[`../../apps/voice-agent/`](../../apps/voice-agent/)
- **对外契约（SSOT）**：[`./contracts.md`](./contracts.md)（第二节 Room Metadata 契约 & 第三节 实时双向字幕契约）
- **延迟预算基线**：[`../architecture/system-overview.md`](../architecture/system-overview.md)（第三节 Voice-to-Voice $\le 1000\text{ms}$）

---

## 一、限界上下文职责

`voice-agent` 是外呼系统的**实时语音 AI 执行面**，作为 LiveKit Agent Worker 运行，负责自动接入新外呼房间，解析话术与音色配置，驱动 **Silero VAD + 流式 ASR + 流式 LLM + 流式 TTS** 全双工对话管道，处理用户随时插话打断（Barge-in），同步双向实时字幕并输出分阶段延迟遥测日志。

---

## 二、模块内部结构

```text
apps/voice-agent/
├── pyproject.toml
├── uv.lock
├── src/voice_agent/
│   ├── main.py              # Worker 启动入口、加载根 .env 并注册到 LiveKit
│   ├── entrypoint.py        # 房间连接、主叫就绪等待、会话启动与开场白播报
│   ├── metadata_parser.py   # 解析校验 Room Metadata JSON，提供缺省与异常回退
│   ├── pipeline_factory.py  # 组装 VAD、插话策略及多供应商语音管道
│   ├── scheduling.py        # 每通电话独立的子智能体事件与分阶段调度
│   ├── call_assistants.py   # 通话子智能体与默认执行计划
│   ├── order_lookup.py      # 模拟查单与耗时工具的异步进度提示
│   ├── speech_agent.py      # 流式标点断句与逐段合成
│   ├── playback.py          # 根据播放位置确认可写入上下文的文本
│   └── telemetry.py         # 订阅管道事件并输出结构化阶段耗时日志
└── tests/
    ├── test_metadata_parser.py
    ├── test_pipeline_and_telemetry.py
    ├── test_scheduling.py
    ├── test_agent_timeout.py
    └── test_speech_agent.py
```

---

## 三、核心行为不变量

1. **自动入房与 Metadata 容错解析**
   - 入房后读取 `ctx.room.metadata`，按 [`contracts.md`](./contracts.md) 第二节提取 `systemPrompt`、`greeting` 与可选 `voice`。
   - 当 `metadata` 为空、损坏 JSON 或字段非法时，输出 `[Metadata]` `WARN` 日志并回退内置默认话术与环境变量默认音色，保障单模块 `console` 模式或独立联调不断连。
2. **开场问候主动播报**
   - 等待主叫参与者就绪且 `greeting` 非空时，主动调用 `session.say(greeting, allow_interruptions=True)` 播报首句问候。
3. **全双工打断（Barge-in）**
   - 开场白和模型回复均可打断。默认使用 Silero VAD 判定插话，语音累计跨过 **200 ms** 即触发取消，无需等待 ASR 出字或句尾判定。低于门槛的瞬时语音活动不会触发这条快速打断路径。
   - 从 VAD 检出有效插话起，Agent 应在 **50 ms** 内停止当前音频输出、清除待播放帧并取消本轮 LLM 和 TTS 生成。会话继续接收用户音频和 ASR 转写，供下一轮回复使用。
   - 已有的 `VOICE_AGENT_MIN_INTERRUPTION_DURATION`（秒，默认 `0.20`）和 `VOICE_AGENT_MIN_INTERRUPTION_WORDS`（默认 `0`）可用于现场调优。非零字数门槛会引入 ASR 等待，延迟验收使用默认值。
4. **流式标点断句与实时字幕**
   - TTS 按中文和英文逗号、句号、问号、感叹号、分号及顿号接收文本。断句跨 LLM 数据块累积，遇到边界就按顺序提交并刷新 TTS 输入，保留有内容的段落的标点。数字之间的半角逗号和句点保留在同一段。
   - LLM 流正常结束时提交剩余文本，跳过纯空白或纯分隔符片段。打断时丢弃未提交文本及尚未播放的音频，下一轮重新累积文本。
   - 双向字幕继续遵循 [`contracts.md`](./contracts.md) 第三节。
5. **打断后的对话上下文回滚**
   - 播报结束时读取 LiveKit 音频出口报告的已播时长，已合成或仍在队列中的音频不计入已播范围。打断时，LiveKit 在同一次提交中把已确认播出的文本写入会话和 Agent 对话历史，下一轮 LLM 读取这份历史。零已播内容时不添加助手消息，正常播完保留完整回复。
   - 完整播出的 TTS 分段直接计入历史。分段中途打断时，有可信词结束时间戳则保留截止播放位置的可匹配文本前缀。没有可用时间戳时保留之前完整播出的分段。为避免把未听到的文字写入上下文，此时本段已播的一部分也可能被省略。
   - 开场白和模型回复遵循相同规则。日志 `[Playback]` 记录 LiveKit 音频出口的已播时长和已确认文本字符数。该时长是 Worker 侧观测值，浏览器扬声器仍受网络与客户端缓冲影响。
6. **多供应商可插拔组装**
   - 支持通过 `VOICE_AGENT_PROVIDER` 一键切换预设（默认 `dashscope` 阿里云百炼，可选 `volcengine` 火山引擎、`global` Deepgram+OpenAI+Cartesia），也支持通过 `VOICE_AGENT_STT_PROVIDER` / `VOICE_AGENT_LLM_PROVIDER` / `VOICE_AGENT_TTS_PROVIDER` 跨供应商混搭。
   - 若 Room Metadata 中传入非空 `voice`，优先覆盖当前会话的 TTS 音色。
7. **全链路延迟可观测日志**
   - 终端必须清晰打印结构化事件标签：`[Room]`、`[Metadata]`、`[Greeting]`、`[VAD]`、`[ASR]` / `[EOU/ASR]`、`[LLM]`（含 TTFT）、`[TTS]`（含 TTFB）、`[E2E]`（端到端响应耗时）与 `[Barge-in]`。

---

## 四、主子智能体调度

- 每通电话由一个主智能体持有独立调度器。主叫就绪触发一次接通，之后按间隔触发定时事件。每条新用户消息触发客户说话事件，每满指定轮数再触发定轮事件。开场白、预生成片段和工具续答不计轮次。会话退出时停止定时器并触发一次挂断。
- 每类事件配置一个有序阶段列表。同阶段子智能体并行，跨阶段串行。每个子智能体在同一事件计划中最多出现一次，只能读取事件和前序阶段的只读结果。单节点失败不阻断其他节点，取消信号向下传递。
- 子智能体提供建议，只有主智能体对外发言。接通和定时的建议按节点保留到下轮，用户及定轮建议只用于本轮。建议仅进入本次模型请求的副本，不写入通话历史或字幕。

### 等待上限、异步任务与 KV 缓存

- 一轮内所有客户说话和定轮阶段共用 300–500 ms 的等待预算，默认 500 ms。到期后主智能体将 `backupPrompt` 直接交给原有语音管道，不再等待模型首字。计时终点为提交降级文本，浏览器听到声音还需加上 TTS 和网络耗时。
- 已启动的慢任务可在后台继续，超时后不再启动后续阶段。后台结果不能直接发声或修改历史。每通电话最多同时运行 16 个客户轮次子任务，单个任务最多运行 5 秒，挂断时取消并回收。
- 只为显式声明可复用的纯文本子智能体缓存客户说话事件。键包含节点名、用户文本和前序阶段结果。相同输入复用尚在执行的任务，成功结果保存在本通电话的内存 KV 中，最多 128 条，默认 30 秒过期。失败、取消和降级话术不入缓存。依赖轮次或通话时间的节点不启用缓存。

### 工具调用时的异步进度提示

- 模拟查单仅在 Worker 显式启用演示模式后注册，不连接真实订单系统。工具先开始异步查询，通话连续空闲超过 500 ms 且查询仍未完成时，最多播放一次“好的，我帮您查一下”。快速返回的工具不播垫词。
- 提示沿用会话的语音输出，允许用户打断，独立于助手的业务回复。查询与提示播放可以重叠。结果通过 LiveKit 工具返回值交回主智能体，提示播放结束后才接续回答。插话中断时不追播旧结果。

## 五、测试与验证基线

- 在仓库根目录执行 `python -m uv run --directory apps/voice-agent pytest -v`，覆盖 Metadata 容错、多供应商组装、遥测、断句顺序、打断后的流取消与上下文回滚。进程内时延测试从 VAD 阈值事件开始计时，检查音频清缓冲及生成退出。
- 浏览器实测从有效插话到下行最后一个 Agent 音频帧，覆盖 WebRTC 传输与客户端播放缓冲。联调步骤见 [voice-agent 使用指南](../../apps/voice-agent/README.md)。
