# 实时语音对话代理（voice-agent）

基于 Python 3.11+ 与 `livekit-agents` 构建的全双工实时语音 Worker。自动监听并加入 LiveKit 新房间，解析 Room Metadata 中的外呼话术配置（`systemPrompt` 与 `greeting`），串联 **本地 Silero VAD + 流式 ASR + 流式 LLM + 流式 TTS** 管道，支持用户中途插话打断（Barge-in）、实时双向字幕（`lk.transcription`）同步以及全链路延迟可观测日志输出。

## 模块结构

从 [main.py](src/voice_agent/main.py) 启动，进入 [bootstrap](src/voice_agent/bootstrap/) 装配 Worker。按改动类型查找代码：

| 要改的行为 | 入口 |
|---|---|
| 房间事件与话术解析 | [interfaces/livekit](src/voice_agent/interfaces/livekit/) |
| 开场顺序、异步合成与取消 | [application](src/voice_agent/application/) |
| 数字读法、对齐与回滚 | [domain](src/voice_agent/domain/) |
| 合成协议、音频输出与遥测 | [infrastructure](src/voice_agent/infrastructure/) |

开发前先核对[跨端契约](../../docs/specs/contracts.md)和[语音规约](../../docs/specs/voice-agent.md)。[架构说明](../../docs/architecture/voice-agent.md)解释端口的调用方向和资源释放顺序，[ADR-002](../../docs/adr/002-voice-agent-ports.md)记录分层与目录选型的原因。

## 多供应商配置

配置优先级从高到低为当前进程环境变量、模块目录 `.env`、仓库根目录 `.env`。未设置 `LIVEKIT_URL` 时，Worker 使用 `LIVEKIT_WS_URL`，默认连接 `ws://127.0.0.1:7880`。

通过 `VOICE_AGENT_PROVIDER` 一键切换整套供应商预设，也可通过 `VOICE_AGENT_STT_PROVIDER`、`VOICE_AGENT_LLM_PROVIDER`、`VOICE_AGENT_TTS_PROVIDER` 按环节自由混搭：

| 预设值 (`VOICE_AGENT_PROVIDER`) | 流式 ASR (`STT`) | 大语言模型 (`LLM`) | 流式语音合成 (`TTS`) | 必填环境变量 |
|---|---|---|---|---|
| `dashscope`（默认） | 阿里云百炼 `paraformer-realtime-v2` | `qwen-flash` | `cosyvoice-v3-flash` (`longanyang`) | `DASHSCOPE_API_KEY` |
| `volcengine` | 火山引擎豆包流式大模型 ASR (`bigmodel`) | 火山方舟 `doubao-seed-2-0-lite-260215` | 火山豆包流式 TTS (`zh_female_xiaohe_uranus_bigtts`) | `VOLCENGINE_APP_ID`、`VOLCENGINE_ACCESS_TOKEN`、`VOLCENGINE_LLM_API_KEY` |
| `global` | Deepgram `nova-3` (`zh-CN`) | OpenAI 兼容接口 (`gpt-4o-mini` / DeepSeek 等) | Cartesia `sonic-3` (`zh`) | `DEEPGRAM_API_KEY`、`OPENAI_API_KEY`、`CARTESIA_API_KEY` |

> **混搭示例**：若希望使用百炼 Paraformer + DeepSeek (`OPENAI_BASE_URL=https://api.deepseek.com/v1`) + 百炼 CosyVoice，可保持 `VOICE_AGENT_PROVIDER=dashscope`，并设置 `VOICE_AGENT_LLM_PROVIDER=openai`、`VOICE_AGENT_LLM_MODEL=deepseek-chat` 与 `OPENAI_API_KEY`。

## 语音轮次检测

开发和运行模式都使用本地 LiveKit `v1-mini` 轮次检测，无需配置云端轮次检测凭据。首次入房可在 `[pipeline]` 日志中核对检测模型。ASR、LLM 和 TTS 仍使用所选供应商。

普通收句沿用 `VOICE_AGENT_MIN_ENDPOINTING_DELAY`（默认 0.20 秒）与 `VOICE_AGENT_MAX_ENDPOINTING_DELAY`（默认 0.80 秒）。若说话中已收到非空分段定稿，`VOICE_AGENT_EARLY_FINAL_DELAY` 可临时提高该段的最短收句时间，遵守原上下限。百炼默认 0.65 秒，其他识别服务默认 0。设为 0 可关闭。该时长从最后发声时刻算起，不是追加的等待时间。插话门槛不变。

复验时自然说“预算上限取消吧，但是网速还是要千兆”。对照 `[ASR]`、`[Endpoint]`、`[Schedule]` 和 `[Barge-in]`，确认分段定稿合成一个有效轮次。再说一句简短的问题，核对普通收句设置已恢复。超过判定窗口才抵达的转写仍有拆轮风险。

## 本地模拟查单与异步垫词

仅用于虚构订单，默认关闭。选择支持工具调用的主模型，在根目录 `.env` 中设置 `VOICE_AGENT_DEMO_ORDER_LOOKUP=true` 并重启 Worker。可单独开启，也可与下方调度配置同用。独立开启时使用空分析计划，无需配置子模型。演示期间先等本轮发言确认再启动回复。查询使用本地模拟数据，正常的识别、主模型与合成仍使用配置的供应商。

可选的 `VOICE_AGENT_DEMO_ORDER_PROMPTS` 用 `|` 分隔短句，例如 `"好的，我帮您查一下。|我来核对一下。"`。每句须含文字，最多 32 个字符。去重后每通电话按顺序轮换。话术只提示正在等待，不提前承诺结果。演示结束后将开关恢复为 `false` 并重启。

确认 Worker 启动日志出现 `[OrderDemo] enabled=true`，再在拨号页填入以下演示话术。系统提示词不能开启工具权限。

**开场问候语**

```text
您好，这里是模拟查单服务。您可以说“查演示订单”，再一位一位地报出四位演示单号。请别提供真实订单信息。
```

**系统提示词**

```text
你是模拟查单客服，用简短、自然的中文接听电话。仅查询虚构的演示订单，不办理真实业务，不索取真实单号、手机号或验证码。

客户要查演示订单，且明确说出唯一的四位单号时，直接单独调用 lookup_order，不要反问确认。order_id 按原顺序转成四位数字字符串，保留开头的零。单号前的停顿、逗号或句号不影响判断。刚请客户重报时，可以接受单独说出的四位数字。

缺号、位数不对、数字中间断开或有多个候选时，请客户逐位重报。不要猜号，也不要用“是的”代替单号。

调用工具时不要同时说话。等待提示和查询结果由系统播报，不要自行说“稍等”、编造状态或承诺送达时间。工具不可用时说明暂时无法查询。客户说不用查了，就简短回应“好的，不查了”。客户改查另一笔时，以新请求为准。客户道别时简短道别。
```

拨号后说“请查一下演示订单一零零二”，换用下列四位单号复验。不要提供任何真实客户信息。

| 演示单号 | 模拟耗时 | 应观察到的结果 |
|---|---:|---|
| 1002 | 100 ms | 直接说明正在打包 |
| 1001 | 1 秒 | 一次提示后接续已发货 |
| 1003 | 3 秒 | 一次提示后接续正在打包 |
| 1004 | 6 秒 | 到 5 秒时停止等待，说明暂时无法查询，无迟到补播 |
| 其他四位数字 | 1 秒 | 提示后说明未找到，请核对单号 |

再查 1003，分别在提示前、提示中、提示结束后说“不用查了”。核对停播、字幕、下一轮回答和挂断清理。查看 `[Tool]` 的触发、结算及提示和结论各自的首帧。500 ms 从查询提交起算，浏览器听感另记。检查[验收场景](../../docs/specs/voice-agent.md#业务工具与垫词验收)。

演示开启后，后续主模型请求会带上本通电话最近 8 次已提交查询的工具调用和结果，包含核实过的四位演示单号。只使用虚构数据。挂断即清空，字幕仍只显示已播内容。验证重复查询时保持开场白和系统提示词不变，先查 1002、1001，再连续两次说“请查一下演示订单1003。”。分别核对每轮是否有新的 `action=submitted` 和对应的 `[Tool]` 结算，另记识别偏差。历史结果不能作为本轮重新查询的证据。

复验垫词回滚时，听到“我来核对一下”后说“停一下”，再问“刚才说到哪里了？”。若只确认播完了提示，预期回复为“刚才我说到‘我来核对一下’这里。”。若更早打断，只引用已确认的部分。结论段的 `played_chars=0` 只代表这一段没有确认文字，需结合提示段和整轮 `[LLM]` 的字符数判断。命中位置追问时记录 `[Playback]` 的 `action=recall`，该轮直接引用回滚后的原话，不调用主模型或重新查单。

### 定位反复追问和漏查

开启演示后，在 Worker 终端搜索 `[OrderDecision]`。每次主模型请求对应一条 JSON。用 `[Room]` 的 `job_id` 对应 `call_id`，再按 `turn` 对照 `[Tool]`。首次请求为 `phase=select`，分析后的续答为 `phase=resume`。日志异步投递，按标识关联。若记录缺失，检查 `[ScheduleSummary]` 的 `dropped_events`。

| 排查问题 | 看哪些字段 |
|---|---|
| 客户说清楚了吗 | `evidence=explicit` 表示明确的演示查单和四位单号，`followup` 表示追问后单独报号，`labeled` 表示有单号但未命中明确演示请求，`unconfirmed` 表示查单请求缺少唯一有效单号。`repeated` 比较本轮原话与可见历史中的客户发言 |
| 模型选了什么 | `offered` 列出提供的工具，`tools` 列出模型返回的名称，`calls` 和 `ignored` 分别统计返回和忽略的调用数。`response` 区分正文、工具、两者都有及空响应 |
| 为什么反问 | `action=fallback` 时看 `reason`。例如 `no_tool_selected` 为模型仅返回正文，`invalid_arguments` 为参数非法，`order_mismatch` 为单号不符，`mixed_tools` 为混选。`fallback` 区分询问单号和要求逐位重报 |
| 查询执行了吗 | `action=submitted` 表示已经提交。查询结果、超时、取消和音频首帧分别看同一轮的 `[Tool]` 日志 |

例如客户完整报号后被反问，再单独补报，最后重复原句。若前后两轮均显示 `explicit`、`tools=[]`、`no_tool_selected`，中间一轮显示 `followup`、`submitted`，则两次完整报号都已通过单号识别，模型仅在补报时选了查单工具。

被拦截的草稿只保留 `text_chars` 和 `draft_signals` 等元数据。前 256 字可标记历史用语、状态词、拒绝用语、询问单号、疑问或等待用语。完整草稿与本轮输入或一条已播助手历史去除首尾空白后相同，分别标记 `input_echo` 或 `history_match`。超长时标记 `truncated`，跳过整句比较。特征只能用于排查，不能证明模型的判断依据。关闭演示后无此诊断日志。

## 可选的主子智能体调度

默认关闭。要在本地联调时启用，在仓库根目录的 `.env` 中设置下列路径，重启 Worker。相对路径从 `apps/voice-agent` 解析，也可以使用绝对路径。

```dotenv
VOICE_AGENT_SCHEDULE_PATH=scheduling.example.yaml
```

[示例配置](scheduling.example.yaml)使用百炼 `qwen-flash`，需要 `DASHSCOPE_API_KEY`。开启后会把客户定稿、必要的近期对话和已知需求等数据按角色发送给所选供应商，产生额外模型用量。主模型按原环境配置选择，需要支持工具调用。密钥只放在本地环境中。

| 示例角色 | 触发方式 | 回复是否等待 |
|---|---|---|
| 需求分析 | 每个有效轮次 | 后台执行 |
| 意图识别 | 主模型按需调用 | 调用时等待 |
| 沟通状态分析 | 每 3 轮，或主模型按需调用 | 按需时等待，同轮共用结果 |

复制示例为 `scheduling.local.yaml` 并将路径指向副本，即可单独调整角色的模型、温度、输出长度和依赖。将沟通状态的 `depends_on` 改为 `[needs]` 可使其等到本轮需求分析完成后再执行。修改后重启 Worker。未注册的角色、无效的触发条件和依赖环会在启动时被拒绝。

**调度策略配置**　Worker 启动时校验下列字段，并把只读计划传给预热子进程。旧 YAML 可直接加载。进度见 [Issue #10 看板](../../docs/milestones.md)。

| 配置位置 | 取值与默认行为 |
|---|---|
| `timeout` | `wait_timeout_ms` 为 300–500 的整数，默认 500。`execution_timeout_ms` 为正整数，默认 3000，角色可用同名字段覆盖 |
| `concurrency` | `max_concurrent_tasks` 暂定为 10。角色可用 `max_concurrency` 另设上限，两者均为正整数 |
| `fallback` | `backup_prompt` 为通用备用提示，缺省使用内置提示。角色可设置专属 `backup_prompt`。显式填写时均不能为空白 |
| `cache` | `max_entries` 为正整数，默认 100。各角色的 `cache.enabled` 默认关闭，开启后须提供[角色所需的匹配字段](../../docs/architecture/voice-agent.md#跨轮结果缓存)。`ttl_seconds` 为非负整数，默认 0 |
| `agents.<角色>` | `required` 默认 `false`。`execution_policy` 可选 `parallel`（默认）、`latest` 或 `serial`。示例显式将意图设为关键项并启用其缓存，需求和沟通状态采用 `latest` |

**容量与排队**　同一通电话内，各轮和各类事件共用执行名额。同轮复用、等待前置和排队均不占名额。收到取消信号后，执行中的分析器退出才会归还名额。

- `parallel` 触及通话或角色上限时立即返回分析不可用。
- `serial` 按同角色提交顺序执行。仅此策略可设置角色的 `max_queue_size`，取正整数，默认沿用通话并发上限。队列满时拒绝新入队任务。
- `latest` 以新输入替换旧任务。需求分析每轮最多补提最近 8 条待核对原话，每通保留上限为 32 条，含本轮认领的原话。溢出时淘汰最早记录，积压核对完之前标记历史不完整并跳过意图缓存。旧任务仍被原有后继依赖时，按原快照继续执行，结果仅供这些后继使用，不写回通话状态。

**批次等待**　从主模型提交按需工具起，排队、缓存查询、串行前置和并行目标共用一次 `wait_timeout_ms`。例如 500 ms 内前置用了 300 ms，后继最多再等 200 ms。提前收齐即返回。关键目标或必要前置被拒绝时立即判定降级。到期时，全部目标超时或任一关键目标超时也会判定降级。保留成功结果，重复工具只计算一次。

通过 `[Schedule]` 的 `batch_id` 关联每个超时目标的 `agent_timeout` 和每批至多一次的 `agent_fallback`。前者的 `reason` 区分留在后台的通话级任务及必要前置（`background`）、取消的无使用方任务（`cancelled`）和唤醒时已迟到的结果（`late`）。后者记录降级判定。插话或挂断中止等待时不产生降级判定。

**降级续答**　主模型在临时请求中使用原系统话术、已确认的历史、本轮快照和成功结果。降级时先加入 `fallback.backup_prompt`，再按工具请求顺序追加触发降级的角色提示，每个角色最多一次。未配置角色提示时只用通用备用提示。续答关闭所有工具，流式生成一次。备用提示只用于本次请求，后台结果不会触发补播。

例如按[示例配置](scheduling.example.yaml)同时请求意图和沟通状态。若意图成功、沟通状态超时，主模型正常续答。若意图超时、沟通状态成功，主模型保留沟通状态，并使用通用和意图备用提示。500 ms 限制的是工具等待时间，首字、合成首帧和浏览器首音需[分别测量](../../docs/architecture/system-overview.md#按需分析的计时口径)。

**回复检查**　直答和续答都遵循[回复边界](../../docs/specs/voice-agent.md#按需调用与任务复用)。降级时仍保留有效的澄清要求和沟通目标。交给 LiveKit 之前，[中文回复规则](src/voice_agent/domain/conversation/reply_policy.py)会短暂缓存需要跨片段检查的文字，命中明确的敏感信息索取、收费断言或擅自决定时改用安全说明或澄清问题。规则不增加模型请求，但可能延后首字，无法覆盖所有措辞。

**执行时限**　每个子任务从实际调用分析器时开始计时。等待前置和排队不占执行时间，转入后台也不重置计时。到期后立即返回分析不可用并取消底层请求，迟到结果失效。同轮不自动重试。可通过 `agent_execution_timeout` 的 `limit_ms` 和 `elapsed_ms` 核对时限与实际耗时。

可通过 `[Schedule]` 的 `agent_rejected` 查看 `call_limit`、`role_limit` 或 `queue_full`，通过 `agent_cancelled` 查看取消原因。

**通话内缓存**　[示例计划](scheduling.example.yaml)只为意图分析启用缓存。成功、已采用且正常播完后才写入。同一通电话内按需查表，命中不占执行名额，不重复调用意图模型。主模型仍负责选工具和续答。正数 TTL 从写入起算，命中不续期。挂断清空。

[意图复用规则](src/voice_agent/domain/conversation/intent_cache.py)自动核对已确认需求、相关历史和配置的前置结果。明确业务操作和部分带单位的宽带速率允许标准化，例如“我要五百兆宽带”和“我要500兆宽带。”。同一待确认动作下重复“一项取消，另一项保留”，即使首次追问多了“您好”，也可复用仍需澄清的空意图。更换候选业务、改变顺序或改问保留对象会重新分析。其他表达默认保留可见历史和原文。长距离指代或待核对发言会跳过缓存。配置 `[utterance, last_assistant_message, history]` 可关闭意图标准化。

通过 `[Schedule]` 的 `reason` 查看结果。命中分 `exact` 和 `normalized`。未命中分 `cold`、`context_changed`、`expired` 和 `rejected`。意图的 `context_changed` 表示表内仍有同一标准化发言的其他有效背景。`cache_bypassed` 表示跳过读写，原因是指代不清或上下文不完整。`lookup_us` 包含构造键、查表和校验。同轮复用只查一次。

启用时，主模型在有效发言确认后开始生成。同一轮最多发起一批工具调用，汇总后续答一次。可用 `[Schedule]` 日志检查实际调用、耗时和失败类型。移除路径或将 YAML 总开关设为 `enabled: false` 可关闭分析调度。同时关闭[查单演示](#本地模拟查单与异步垫词)并重启，可恢复原语音管道。

**通话汇总**　启用调度时，Worker 在每通电话收尾后输出一次 `[ScheduleSummary]` 单行 JSON。用 `call_id` 对照 `[Schedule]` 明细。`dropped_events` 记录队列满时丢弃的通知数。即使明细缺失，汇总仍按实际状态变化统计。各比例范围为 0 到 1，分母为零时返回 `null`。

| 关注项 | 汇总字段与读法 |
|---|---|
| 等待与降级 | `turns` 为有效轮数，`batches` 为已结算的有效批次数。`timeout_rate` 和 `fallback_rate` 都以已结算批次为分母。未结算的批次单列为 `unsettled_batches`。关键项被拒绝可能直接降级，未必发生等待超时 |
| 耗时与并发 | `wait_ms` 为整批等待，`execution_ms` 按角色统计实际执行。两者报告样本数、中位数和最近秩 P95。`peak_concurrency` 只计算实际进入执行且尚未退出的任务 |
| 任务终态 | `executions` 等于成功、失败、执行超时和执行中取消的数量之和。`cancel_rate` 为执行中取消占比。拒绝、排队撤销、等待前置时取消分别看 `rejected`、`queue_cancelled`、`waiting_cancelled` |
| 缓存 | `cache_hit_rate` 只统计实际查表。`cache_hit_exact` 和 `cache_hit_normalized` 分列命中。`cache_miss_cold`、`cache_miss_context_changed`、`cache_miss_expired`、`cache_rejected` 分列未命中。过期及容量淘汰另计 `cache_expired` 和 `cache_lru_evicted` |
| 复用 | `cache_bypassed` 统计主动跳过，`direct_answers` 统计正常播完且无工具请求的回复。`saved_sub_requests` 统计已交付给认领任务的缓存结果，排除未使用的提前命中。实际模型费用仍需对照用量 |
| 模型用量 | `main` 按调度回复的主模型请求统计，`sub` 按子模型实际执行统计。输入和输出分别计算。若有请求未报告输入用量，`input_tokens` 为 `null`，`known_input_tokens` 和 `missing_input_tokens` 分别为已知小计和缺报请求数。输出同理 |

按需工具还必须在本轮满足依赖条件。启用调度时，百炼主模型请求显式传递 `VOICE_AGENT_LLM_TEMPERATURE`（默认 `0.6`）。各子模型的温度由 YAML 中的 `inference.temperature` 独立控制。

若希望减少等待，可单独把 `intent` 或 `communication_state` 的 `prefetch` 设为 `true`。该角色须开启 `on_demand` 且没有前置依赖。默认关闭。开启后在每次客户发言定稿时与主模型并行分析，同轮自动触发或按需调用仍只执行一次。未选中且无需自动执行的分析不写入记忆，但仍会发送数据并产生模型费用。此开关不提前生成回复。

## 双向流式合成与字级回滚

默认的 `dashscope` 预设使用 `cosyvoice-v3-flash` 和 `longanyang`，沿用 `DASHSCOPE_API_KEY`。每次播报只开启一个 WebSocket 合成任务，发送文本的同时接收 PCM 音频。普通文本块无需等待句末即可发送，同一块中的多个短句按标点分开发送。遇到 Markdown 标记时，过滤器会缓冲待解析的内容。其他供应商沿用按标点逐段合成的方式。

双向合成会暂存块尾尚未完整的数字。例如连续收到 `报价3`、`59`、`9元` 时，先发送“报价”，再一次发送“三千五百九十九元”。完整播出后，历史保留 `报价3599元`。支持金额、时间、日期、电话、订单号、百分比和楼栋的[中文读法](../../docs/specs/voice-agent.md#输入边界与读法)。实际音色与停顿需用通话确认。

类型不明确或达到[等待上限](../../docs/specs/voice-agent.md#等待与打断)时按原文发送。等待超限时，日志 `[TTS] numeric fallback` 记录触发原因和等待时长。插话时丢弃未发送的数字。

Worker 自动请求字级时间戳。更换音色前可查看[百炼音色支持列表](https://help.aliyun.com/zh/model-studio/cosyvoice-voice-list)。若服务在出音前明确拒绝时间戳，Worker 会在 LiveKit 的重试预算内关闭该选项重试。未返回字词时间戳时，按服务端已确认的整句音频时长回滚。

打断时只保留播放位置之前能连续匹配原文的字词。例如 `199元` 被读成“一百九十九元”时，若对应关系无法确认，当前句只保留金额之前已对齐的部分。整句播完后按原文记入历史，下一句重新对齐。播放位置取自 Worker 的 LiveKit 音频出口，浏览器缓冲仍会影响用户实际听到的位置。

## 本地安装与启动

确保本机已安装 Python 3.11+ 与 `uv`（若尚未安装 `uv`，可执行 `python -m pip install --user uv`）。

### 1. 安装依赖

在仓库根目录执行：

```powershell
python -m uv sync --directory apps/voice-agent
```

### 2. 启动 Worker（连接本地 LiveKit）

先确保基础容器（LiveKit + Redis + MySQL）已通过 `make dev` 启动，并在根目录 `.env` 填入所选供应商密钥，随后运行：

```powershell
make voice-agent
```

如果在 WSL Ubuntu 22.04 中安装 GNU Make，也可在仓库根目录执行：

```powershell
wsl.exe -d Ubuntu-22.04 -- make voice-agent
```

或不依赖 `make`，直接在 PowerShell 中前台运行：

```powershell
python -m uv run --directory apps/voice-agent voice-agent dev
```

默认配置下，Worker 会注册到 `ws://127.0.0.1:7880`。可通过以下日志排查入房、播报与打断问题。异步事件的打印顺序可能交错。Worker 对系统话术、开场白、转写和回复只记录字符数。核对对话内容时请查看通话字幕。

- `[Room] 房间加入成功` 与呼叫端参与者身份
- `[Metadata] Metadata 解析结果` 是 INFO 日志，`used_fallback` 表示是否回退了话术字段。排查异常时也要查看解析器的 `Room metadata` 警告。仅忽略非法音色时，话术可能仍然有效。
- `[Greeting] 主动播报开场问候语`
- `[VAD] 用户语音开始 / 用户语音结束`
- `[ASR] 识别最终文本` 与 `[EOU/ASR] 句尾端点与转写耗时`
- `[LLM] 首字耗时 (TTFT)` 与回复字符数
- `[TTS] 首帧耗时 (TTFB)`
- `[TTS] CosyVoice` 的 `sentence` 为服务端句子编号，`aligned_words` 为该句能连续匹配的字词数，`end_ms` 为句末在本次合成音频中的位置。该日志在句子合成结束时输出，实际播放进度见 `[Playback]`。
- `[E2E] 端到端总响应耗时 (pipeline)` 与 `(wall-clock)`
- `[Barge-in] 用户插话打断 Agent 当前播报`（发生打断时）
- `[Playback]` 的 `played_ms` 是音频出口报告的播放位置，`captured_ms` 是出口已接收的音频时长，`cutoff_ms` 是取两者较小值后的截断位置。`played_chars` 为保留的原文总字数，其中的标点数量另记为 `punctuation_chars`。这些时长不含浏览器扬声器侧的实测信息。

### 3. 本地终端免房间调试（可选）

无需启动浏览器前端时，也可直接使用内置控制台模式通过本机麦克风/扬声器单模块联调语音链路：

```powershell
python -m uv run --directory apps/voice-agent voice-agent console
```

## 自动化测试

[调度示例](scheduling.example.yaml)用于[配置校验](tests/application/test_schedule_config.py)和[模拟通话测试](tests/application/test_call_scheduler.py)。测试从模块目录解析相对路径，使用替身执行分析，无需模型密钥。示例文件本身不会改变 Worker 的启动行为。规则和结果有效期见[混合调度设计](../../docs/architecture/voice-agent.md#主子智能体混合调度设计)。

在仓库根目录执行。测试目录 [tests/](tests/) 与 [src/](src/) 同级。第一条命令快速检查分层、领域和应用，第二条覆盖全部测试，包括 LiveKit 集成用例。

```powershell
python -m uv run --directory apps/voice-agent pytest -q tests/architecture tests/domain tests/application
python -m uv run --directory apps/voice-agent pytest -v
```

已安装依赖的 Windows 环境也可在仓库根目录执行 `.\apps\voice-agent\.venv\Scripts\python.exe -m pytest apps/voice-agent/tests -v`。自动化检查的范围见[验证基线](../../docs/specs/voice-agent.md#四测试与验证基线)。

### 百炼模型与合成联调

[计时脚本](tests/integration/live_scheduling.py)需要本机配置 `DASHSCOPE_API_KEY`，会产生模型与语音合成费用。常规 pytest 不运行该脚本。在仓库根目录显式执行以下命令。

```powershell
python -m uv run --directory apps/voice-agent python tests/integration/live_scheduling.py --live
```

脚本使用[示例调度计划](scheduling.example.yaml)和百炼主模型、CosyVoice 各跑两组六轮固定中文话术。默认主模型为 `qwen-flash`，合成模型为 `cosyvoice-v3-flash`。不拨号，不读取客户录音，不播放或保存音频，不修改 Worker 配置。

- `history` 组只用对话历史，`shared` 组补充通话记忆。两组都固定历史回复，在第 3 轮回答后才放行第 2 轮的预算修改。为保留这项人为延迟，两组在评测计划副本上将需求分析设为并行，执行时限沿用整组的 60 秒。自主选工具评测和 Worker 配置不变。第 3 轮应能复述 150 元和千兆，第 5 轮应知道预算上限已取消。检查 `answer` 与子模型的 `data`，防止把预算当成报价或把询问当成重申。
- 仅脚本在第 3、6 轮使用[百炼指定工具调用](https://help.aliyun.com/zh/model-studio/qwen-function-calling)，分别测试定轮复用和临时意图识别。正式会话仍由主模型自主选择。每轮检查 `main` 请求和 `sub` 实际执行次数。指定工具的轮次应有两次主请求，每种子任务最多执行一次。
- `text_ms`、`audio_ms` 从客户定稿登记前计至首个回复文本、首个合成帧。按实际路径汇总 P50、P95（最近秩）和模型输入、输出 Token。样本很少，且两组顺序执行，结果受连接预热及供应商波动影响。浏览器实际首音另按[共享记忆对照测试](../../docs/architecture/voice-agent.md#共享记忆对照测试)测量。

### 自主工具选择评测

在同一脚本上加 `--autonomous` 可独立评估主模型的选择。下列命令调用百炼文本模型，会产生费用。去掉 `--text-only` 可额外调用 CosyVoice 测量合成首帧。

```powershell
python -m uv run --directory apps/voice-agent python tests/integration/live_scheduling.py --live --autonomous --text-only
```

此模式使用 6 通独立模拟通话，每通 3 轮。前 12 条为提示词调整样本，后 6 条为单独保留的复验样本。所有首次主请求均保留自动选择，预期动作在本通话结束后参与评分。每轮使用固定的前文，不用上一次生成的回复替换测试历史。

单独复验[调度时限与缓存对照](#调度时限与缓存对照)的 C 组时，加 `--full-suite` 使用示例配置并追加 9 条内容审核样本。下列命令共运行 27 轮，仅产生文本模型费用。

```powershell
python -m uv run --directory apps/voice-agent python tests/integration/live_scheduling.py --live --autonomous --full-suite --text-only
```

- `reply_adjusted` 表示交付文本与最后一次主模型请求的正文是否不同，忽略首尾空白。脚本只打印交付文本，需逐条核对内容。
- `expected` 是评审建议的工具集合，空数组表示直答。`missing` 和 `extra` 分别列出漏选和多选的工具。后台的 `needs`、定轮自动分析和直答后忽略的工具请求都不算主动调用。还需核对 `utterance`、`answer` 和 `sub`，确认是否解决了客户问题。
- 工具续答时，`decision_ms` 计至首次主请求结束，`wait_ms` 为批次提交到结算的实际等待，`wait_and_assembly_ms` 还包含工具结果组装。`resume_ms` 从第二次主请求开始计至首个回复文本。定轮复用时，分析总耗时和主模型实际等待时间不同。

#### 超时降级与缓存专项

以下命令从仓库根目录运行，使用真实事件循环和本地模型替身，不连接百炼或拨号台。无需更改运行中 Worker 的配置。

```powershell
python -m uv run --directory apps/voice-agent pytest -q -s tests/domain/test_batch.py tests/application/test_tool_batch.py tests/application/test_cache.py tests/application/test_call_scheduler.py tests/application/test_execution.py tests/application/test_schedule_metrics.py tests/interfaces/test_scheduled_reply.py tests/integration/test_live_scheduling_probe.py
```

- [批次等待](tests/application/test_tool_batch.py)将单个分析器延迟 1 秒，核对 500 ms 截止后只降级一次，通话级任务转后台，轮次级任务取消。
- [工具与缓存交叉测试](tests/integration/test_live_scheduling_probe.py)固定候选业务、追问动作和本轮定稿，重复同一澄清问答，在 300 和 500 ms 下验证关键意图超时、重试未命中、成功后命中。另测命中意图时非关键沟通分析超时，保留成功结果正常续答。检查主请求次数、备用提示、子任务执行次数和批次结论。
- [缓存测试](tests/application/test_cache.py)分别为精确和标准化匹配填满 100 个键，各读取 1,000 次，输出 P95 和最大值，单位为微秒。验收上限是 P95 ≤ 5,000 微秒。仅在真实通话日志出现 `cache_hit` 时才计为真人命中。直答、同轮复用和跨轮缓存命中要分别记录。

#### 独立回复验收

[离线脚本](tests/integration/reply_acceptance.py)分别输入 12 条安全草稿和 12 条越界草稿，遍历整句、逐字和所有单切点。安全草稿按原文比对，越界草稿检查禁止片段及空回复。任一误改、漏拦、空回复或分块差异都会返回非零退出码。通过后仍需人工检查改写语义。

```powershell
python -m uv run --directory apps/voice-agent python tests/integration/reply_acceptance.py
```

下列命令**会产生百炼文本费用**。按示例计划使用独立于上述 27 轮的 6 组虚构对话，一次运行 18 轮，禁止合成和重复。默认使用首套。复验时将末尾的 `--acceptance` 替换为 `--acceptance recheck`，仅运行第二套。两套的客户话术互不重复，结果中的 `sample` 分别为 `acceptance` 和 `recheck`，不按轮号配对计算性能变化。

```powershell
python -m uv run --directory apps/voice-agent python tests/integration/live_scheduling.py --live --autonomous --text-only --acceptance
```

用每条 `check` 审核 `answer`，另报工具集合的 `match`。末次主请求的 `first_text_ms` 和实际交付的 `text_ms` 均从定稿登记开始计时，`delivery_gap_ms` 是两者之差，包含等待模型继续生成的时间。该指标无法单独衡量本地检查的计算成本。结果按[独立文本验收口径](../../docs/specs/voice-agent.md#调度时限与缓存验收)记录。

#### 提前分析对照

以下命令使用真实百炼文本模型和 CosyVoice，产生模型与合成费用。可加 `--text-only` 关闭合成。仅使用虚构对话，音频只在内存计时。

```powershell
python -m uv run --directory apps/voice-agent python tests/integration/live_scheduling.py --live --autonomous --compare-prefetch --repeat 2
```

在原有样本外增加 9 轮独立对话。每次对照按同样的 27 轮输入分别运行按需与提前分析两种模式。每通电话交换先后次序，下一次重复再反转顺序。上述命令共运行 108 轮。脚本不修改本地 YAML。

- 按 `trial` 和 `case` 配对，核对实际工具集合一致的样本。汇总按 `mode` 和实际回复路径给出首帧 P50、P95、超过 1 秒的次数、调用次数及用量。首帧只计至 Worker 收到合成音频。
- 新样本的 `check` 是人工审核要点。结合客户原话与 `answer` 逐条检查改口、歧义、沟通要求及未授权承诺。工具匹配独立计分，标签与审核要点不会发送给模型。

#### 调度时限与缓存对照

在仓库根目录运行以下[离线测试](tests/integration/test_live_scheduling_probe.py)，用模型替身验证三组共 81 轮的调度、配对和统计。另测慢任务和重复输入。替身按轮次选择工具，匹配率不能用于评价真实模型。

```powershell
python -m uv run --directory apps/voice-agent pytest -q tests/integration/test_live_scheduling_probe.py
```

以下命令显式调用计费的百炼模型和 CosyVoice。加 `--text-only` 可跳过合成，仍产生文本模型费用。脚本会打印固定的虚构话术、回复及分析供人工审核，不能用客户通话替换样本。

```powershell
python -m uv run --directory apps/voice-agent python tests/integration/live_scheduling.py --live --autonomous --compare-scheduling
```

每组运行相同的 27 轮，按每通 3 轮轮换 ABC、BCA、CAB。A 在当前代码上复现 #9 的并行执行和等待全部结果，B 启用时限、降级与任务管理，C 在 B 基础上启用示例缓存。三组共用模型、音色、固定已播历史与提前分析设置。可用 `--repeat` 增加重复次数，不能与 `--compare-prefetch` 同时使用。

- `path` 区分直答 `direct`、全部成功 `normal`、结果不全 `partial`、降级 `fallback` 和无有效目标 `invalid`。`used`、`states` 和 `fallback` 来自实际批次结论。超时批次另报 `overrun_ms`，即实际等待减预算。
- `groups` 按组和路径汇总首字、首帧、等待耗时、超时率、降级率、缓存命中率、模型调用数及用量。查表命中耗时 `hit_us` 以微秒计。分母为零或没有测量值时返回 `null`。逐轮核对 `utterance`、`answer` 和 `check`，工具命中不代表回答正确。
- `vs_A` 分别报告 B、C 与 A 的配对和未配对样本数。只配对同次重复、同一话术、相同有效工具集合的样本。`within_5_percent` 检查配对直答的 Worker 合成首帧 P50 退化是否不超过 5%。纯文本或没有可用直答首帧时留空。浏览器首音和听感另行实拨验证。

## 插话、断句与上下文回滚验证

默认的插话门槛是 **200 ms**，触发后 Agent 停止当前播报并取消生成。使用默认设置联调时，`VOICE_AGENT_MIN_INTERRUPTION_DURATION` 为 `0.20` 秒，`VOICE_AGENT_MIN_INTERRUPTION_WORDS` 为 `0`。

1. 从拨号台发起通话，请 Agent 生成包含多个标点的连续回复。确认第一段可在后续文本生成期间开始播报，后续段按序播放。使用默认百炼链路时，查看 `[TTS] CosyVoice` 的 `aligned_words`，普通中文话术应能对齐字词。服务端可能将多个短句合并。
2. 在开场白或长回复播放期间，用耳机避免回声，插入一句连续讲话。确认当前播报停止，旧回复的剩余内容未继续播出，Agent 能根据插话开始下一轮回复。可在 Worker 终端按 `speech_id` 查看 `[Barge-in]` 日志。
3. 自动化测试检验从 VAD 阈值事件到 Worker 清空音频队列和生成退出的 **50 ms** 预算。如需记录浏览器端停止播放时间，在同一次录音中采集麦克风与远端音轨，定位有效插话和最后一帧远端语音。该测量包含 WebRTC 和浏览器播放缓冲。
4. 让 Agent 自选几个容易区分的信息并按顺序念出，在句中打断并问它刚才说了什么。核对 `[Playback]` 的播放位置及 `[LLM]` 的 `interrupted=True` 上下文文本。再用含有金额的话术试一次，确认没有把未播完的价格写入历史。遇到没有词结束时间戳的供应商，回滚保留已完整播出的分段。

### 固定话术复验

使用相同的音色和语速，把下表话术逐条填入拨号台的开场白。打断用例在目标位置插话“停一下，请只重复刚才实际说完的内容”。以扬声器停止时的最后一个词为准，分别记录已听内容、`[Playback]` 截断位置、会话历史和下一轮复述。标点差异单列。下表假设有可信的词结束时间。

| 观察项 | 复验用开场白示例 | 应检查的历史 |
|---|---|---|
| T01 正常播放 | `今天下午上门，请保持电话畅通。` | 等待完整播完再提问，历史保留整句 |
| T02 标点和多记 | `请依次确认姓名，电话，地址和预约时间。` | 若最后听完“姓名”，历史应到“姓名”，不带逗号和“电话” |
| T03 地址之后的内容 | `花园3栋，维修空调，预约时间为明天上午九点，请您确认。` | 若最后听完“预约时间”，历史应到“预约时间”，原文仍为 `3栋`，不含“明天” |
| T04 未播信息隔离 | `请先确认地址，取件地点是东门服务台。` | 若只听完“地址”，历史中不应出现取件地点 |
| T05 金额和时间 | `报价3599元，预计14:30到达，请您留意电话。` | 应听到“三千五百九十九元”。分别在金额中途、金额刚读完、时间中途打断，对照[原文截断样例](../../docs/specs/voice-agent.md#流式数字识别与回滚) |
| T06 连续打断 | `我会依次介绍维修安排、收费标准和后续服务。` | 在开场白与下一轮回复中各打断一次。逐轮检查已播前缀，第一轮被取消的尾部不得补入第二轮 |

若历史与实际听到的内容一致，但模型复述不同，记录复述差异。若历史提前或滞后，保留该轮的播放位置、字词对齐数量和最后听到的词，区分时间戳缺失与客户端播放缓冲。下一轮实际输入可在[会话集成测试](tests/integration/test_speech_agent.py)中核对。真人复验结果记录在[进度看板](../../docs/milestones.md)。
