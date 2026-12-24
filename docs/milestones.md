# VoxAgent 里程碑与节点进度跟踪

> **说明**：本文件是项目时间维度（里程碑目标、Issue 拆解与验收状态）的**唯一进度看板**。各模块当前的完整业务规则、接口真值与架构设计请查阅 [`specs/`](./specs/) 与 [`architecture/`](./architecture/)。

---

## Milestone 1: v0.1 - L1 全双工基础通话（已完成）

**里程碑目标**：拉通 `dialer-console`（浏览器） ↔ `LiveKit` ↔ `voice-agent`（实时语音管道） ↔ `call-control`（通话控制与 Token 服务），实现 **1 秒内**基础全双工语音对话与实时双向字幕。

### 开发节点（Issues）

#### ✅ Issue #1 `[infra]` 初始化 Monorepo 目录结构与 Docker Compose 基础环境
- **模块标签**：`mod:infra` | **优先级**：`P0-blocker` | **开发分支**：`infra-dev` | **状态**：已完成
- **关联文档**：[`specs/infra.md`](./specs/infra.md)、[`adr/001-infra-and-ddd-naming.md`](./adr/001-infra-and-ddd-naming.md)
- **验收标准**：确立 DDD 业务命名目录结构；一条 `make dev` 命令幂等拉起 LiveKit Server、Redis、MySQL 并全部通过健康检查。

#### ✅ Issue #2 `[call-control]` 搭建 Spring Boot 控制面并实现房间创建与 Token 签发接口
- **模块标签**：`mod:call-control` | **优先级**：`P0-blocker` | **开发分支**：`call-control-dev` | **状态**：已完成
- **关联文档**：[`specs/call-control.md`](./specs/call-control.md)、[`specs/contracts.md`](./specs/contracts.md)、[`architecture/call-control.md`](./architecture/call-control.md)
- **验收标准**：基于 DDD 四层实现 `POST /api/calls/start`，完成话术校验与默认值回退，创建 LiveKit 房间写入 Metadata，签发前端鉴权 JWT 并持久化 `call_record`。

#### ✅ Issue #3 `[voice-agent]` 接入 LiveKit Agents 跑通 VAD + 流式 ASR + LLM + 流式 TTS 链路
- **模块标签**：`mod:voice-agent` | **优先级**：`P0-blocker` | **开发分支**：`voice-agent-dev` | **状态**：已完成
- **关联文档**：[`specs/voice-agent.md`](./specs/voice-agent.md)、[`specs/contracts.md`](./specs/contracts.md)
- **验收标准**：Agent 自动入房解析 Room Metadata（含 `greeting`、`systemPrompt` 与可选 `voice`）并主动播报开场问候；支持全双工流式回复、随时插话打断（Barge-in）、`lk.transcription` 字幕同步及终端分阶段延迟日志输出。

#### ✅ Issue #4 `[dialer-console]` 开发网页模拟拨号台与实时双向字幕面板
- **模块标签**：`mod:dialer-console` | **优先级**：`P0-blocker` | **开发分支**：`dialer-console-dev` | **状态**：已完成
- **关联文档**：[`specs/dialer-console.md`](./specs/dialer-console.md)、[`specs/contracts.md`](./specs/contracts.md)
- **验收标准**：点击“模拟外呼”连接麦克风并入房，支持可选话术/音色配置、静音切换、挂断彻底释放麦克风、自动播放恢复提示及双向流式字幕原地刷新；支持根目录 `.\start.ps1` / `make all` 四端一键联调。

---

> M2–M4 的 Issue 编号和优先级取自 GitHub，状态记录本仓库的开发与验收进度。标为「计划」的开发分支为拟用名称。

## Milestone 2: v0.2 - L2 打断回滚与星型多智能体底座（待完成）

**里程碑目标** 实现低延迟语音打断和对话上下文回滚，搭建 `1 主 + N 子` 星型调度，并在子智能体或工具调用耗时时保持通话流畅。[GitHub 里程碑 2](https://github.com/charles-xue/vox-agent/milestone/2)

### 开发节点（Issues）

#### ✅ Issue #7 `[voice-agent]` 实现毫秒级插话打断与流式标点断句

- **模块标签** `mod:voice-agent` | **优先级** `P0-blocker` | **开发分支** `barge-in-dev` | **状态** 已通过本地验收 | **附加标签** `perf`
- **关联文档** [`specs/voice-agent.md`](./specs/voice-agent.md)、[`architecture/system-overview.md`](./architecture/system-overview.md)
- **验收标准** 检测到超过 **200 ms** 的有效插话后，在 **50 ms** 内停止播报并取消当前生成协程。LLM 输出按逗号、句号断句后逐段送入 TTS。[GitHub Issue #7](https://github.com/charles-xue/vox-agent/issues/7)
- **验证结果** 2026-12-22 在 `9c65dda` 上通过 29 项自动化测试和浏览器真人通话验收。此前本地 LiveKit 房间使用模拟 VAD 事件和合成音轨联调 4 次，Worker 停播并取消生成均在 **4 ms** 内，RTC 订阅端最后一帧在阈值事件后 **66–87 ms** 收到。真人验收未单独测量浏览器端到端时延。

#### ⬜ Issue #8 `[voice-agent]` 实现打断后的上下文回滚

- **模块标签** `mod:voice-agent` | **优先级** `P0-blocker` | **开发分支** `context-rollback-dev` | **状态** 开放（T02 已完成三轮真人复验，关键业务信息与复述异常待核验）
- **关联文档** [语音规约](./specs/voice-agent.md)、[双向合成与回滚设计](./architecture/voice-agent.md#双向合成的数字读法与原文回滚设计)、[跨端契约](./specs/contracts.md)
- **验收标准** 跟踪 TTS 实际播放的字数和时长。打断后，对话历史只保留用户已听到的内容，下一轮以实际播出的部分作为上下文。[GitHub Issue #8](https://github.com/charles-xue/vox-agent/issues/8)
- **双向合成验收** 默认 CosyVoice 在同一任务内边发文本边收音频，句中打断时按可信字词结束时间保留已播前缀。缺少字词时间时仅保留已播完的句子。
- **自动化基线** `cad2771` 的 49 项测试通过，覆盖双向收发、标点断句、时间戳修订、金额截断保护、缺失降级、重采样、开场白和连续打断等场景。内存音频出口模拟播放到“您”时，下一轮 LLM 输入只保留“您”。此前本地 LiveKit 房间使用合成音频和模拟 VAD 事件联调，打断后会话历史和下一轮 LLM 输入均只包含第一段已播文本。
- **2026-12-22 真人验收** T01 正常播放、T04 未播信息隔离、T06 连续打断通过。T02 复述多约两个字符（含标点），尚未确认偏差发生在历史写入还是模型复述。T03 已听到预约时间，复述仅到居住地址。T05 金额逐位朗读，金额中途打断的保护效果尚待验证。
- **数字识别与暂存** 首阶段 74 项自动化测试通过。双向合成模拟验证了普通前缀先发、跨块金额和时间完整提交、超时透传及插话丢弃缓存。
- **中文读法转换** 第二阶段 104 项自动化测试通过。模拟 WebSocket 已验证发送中文读法，LiveKit 会话搭配内存音频出口验证了开场白四处打断后历史与下一轮模型输入保留原文。
- **2026-12-23 回滚验证** 第三阶段 134 项自动化测试通过。覆盖原文金额、时间与透传尾数的跨句保护、标点和读法差异、时间戳修订、迟到事件和音频出口上限。模拟对话验证听完“预约时间”后，会话和下一轮模型输入都保留至“预约时间”。浏览器播放偏差和实际音色仍需按[固定话术](../apps/voice-agent/README.md#固定话术复验)复验。
- **复验条件** 按[语音代理规约](./specs/voice-agent.md#流式数字识别与回滚)验证不同分块下的读法、句中打断后保留的原文、下一轮模型输入和缓冲时延。分别复测 T02、T03、T05，回归其余三项及插话停播时限。
- **2026-12-24 真人复验** 在 `1c203b9` 上按 T02 话术测试三轮，实际听到的末字分别为“话”“电”“间”。三轮助手历史和下一轮模型输入均与听感一致，未发现开场白字词时间戳重叠或关键时间戳迟到。第二轮复述少播“电”，第三轮模型重复了用户指令。

**#8 待办**　按[固定话术](../apps/voice-agent/README.md#固定话术复验)分别核对实际听感、历史、模型输入与输出、复述音频。

- [ ] 排查复述尾字遗漏。对照逗号后剩余 1～5 个汉字的情况，采集复述阶段的 TTS 请求分块、字词时间戳和音频时长，确认“电”在哪一步丢失。
- [ ] 复测模型误复述用户指令的情况，单独记录模型回答与已提交助手历史的差异。
- [ ] 跟踪偶发连续漏掉 3～5 个字的反馈。本次三轮未复现，复现时按同一轮的播放位置和字词时间戳定位。
- [ ] 真人复验 T03 预约时间、T05 金额与时间及 T06 连续打断。核对插话能否及时停播，已完整播出的关键值须保留，未播完的值不得提前写入历史。

#### ✅ 语音代理内部重构

- **范围** 在 `context-rollback-dev` 现有回滚实现上拆分领域、应用、适配器和启动装配。参见[依赖约束](./specs/voice-agent.md#依赖约束)、[模块架构](./architecture/voice-agent.md)和 [ADR-002](./adr/002-voice-agent-ports.md)。
- **验收** 保留原有 134 项自动化用例，通过分层依赖检查和无 SDK 的会话、合成测试。沿用现有启动命令、配置及跨端契约。浏览器真人验收单独跟踪在 #8。
- **2026-12-23 自动化验证** 保留原有 134 项测试，新增 12 项，合计 146 项通过。禁用第三方包后，领域与应用的 13 个模块均可单独导入。Worker 命令行帮助可正常加载。

**规约核对待办**　[语音规约](./specs/voice-agent.md#三核心行为不变量)要求 Metadata 异常告警带 `[Metadata]` 标签。[解析器](../apps/voice-agent/src/voice_agent/interfaces/livekit/metadata_parser.py)已记录警告，但标签仅见于解析结果的 INFO 日志。后续补齐告警标签，并在[解析测试](../apps/voice-agent/tests/interfaces/test_metadata_parser.py)同时校验日志级别与标签。

#### ⬜ Issue #9 `[voice-agent]` 构建主子智能体星型 DAG 调度器

- **模块标签** `mod:voice-agent` | **优先级** `P0-blocker` | **开发分支** `agent-scheduling-rework-dev` | **状态** 开放（第四阶段自主调度与延迟评审，浏览器端待实测）
- **关联文档** [主子智能体混合调度](./specs/voice-agent.md#主子智能体混合调度)、[混合调度设计](./architecture/voice-agent.md#主子智能体混合调度设计)、[系统概览](./architecture/system-overview.md)

**第四阶段自主选择复验（2026-12-24）**　[评测命令](../apps/voice-agent/README.md#自主工具选择评测)和[固定样本](../apps/voice-agent/tests/integration/live_scheduling.py)使用 `qwen-flash` 自主选择工具。调整主模型说明、区分业务意图与沟通偏好，并隐藏当轮前置条件不满足的工具。离线拦截请求确认 `livekit-plugins-aliyun 1.9.1` 的构造参数未传入请求，启用调度时用[适配器](../apps/voice-agent/src/voice_agent/infrastructure/livekit/dashscope.py)显式传递主模型温度，复验使用 0.6。关闭调度沿用原管道。全量离线测试 244 项通过。

- **动作选择** 先标注直答或建议的工具集合。原始基线 12 轮均直答，5/12 符合预期。最终版本原样本 7/12、保留样本 5/6，共 12/18 符合预期。候选提示词曾在调整样本上达到 11/12，但有回答不切题，不能当成最终效果。上述为小样本单次记录，工具集合命中不保证回答正确。
- **多选 3 轮** 第 4、8、16 条分别是缺少比较对象、明确修改预算和明确要求放慢语速，可以直接追问或回应。第 8 条额外等待意图识别 470 ms，首帧 1473 ms。
- **漏选 3 轮** 第 2、9、12 条涉及相互冲突或指代不清的操作。第 2 条直接追问尚可，第 9 条遗漏了客户希望保留细节的要求，第 12 条直接推断客户要保留原方案。第 11 条尽管选中了沟通状态分析，仍转去介绍产品。后续评审要同时看是否避免误承诺、是否核实歧义及能否减少无效等待。

| 最终版本实际路径 | 轮数 | 首字 P50 / P95（ms） | CosyVoice 首帧 P50 / P95（ms） | 首帧超过 1 秒 | 主子模型合计 Token |
|---|---:|---:|---:|---:|---:|
| 直接回答 | 8 | 181.5 / 233.1 | 518.8 / 656.1 | 0/8 | 7485 |
| 自主工具续答 | 10 | 850.6 / 932.1 | 1194.7 / 1472.6 | 7/10 | 13615 |

工具续答的首次主请求、等待分析与组装、续答至首字的 P50 分别为 286.5、380.4、184.8 ms。第 3、15 条复用已启动的定轮分析，实际等待 258.5 和 173.8 ms。各段中位数不直接相加。各组 P95 均为组内最大值。起点为客户定稿登记，终点为 Worker 合成首帧，未计入识别、端点和浏览器播放。路径间输入不同，不能据此把延迟差全部归因于某个组件。

- **第三阶段（2026-12-24）** 使用 [百炼联调脚本](../apps/voice-agent/README.md#百炼模型与合成联调)运行 `qwen-flash` 和 `cosyvoice-v3-flash`。按固定话术先跑仅历史组，再跑共享记忆组。每组 6 轮。全部使用虚构客户定稿和固定已播历史，合成帧只在内存计时。常规离线回归 239 项通过。
- **模型纠偏** 初测发现模型把金额返回为数字、混用单轮和补提的来源引用、把询问历史当成重申、照抄沟通状态示例。分开单轮与补提提示词，明确值必须保留单位，避免用占位文本示范非空沟通状态。保留原有校验。在下表对应的 12 轮中，所有子任务均通过校验。两组都在第 2 轮结果仍被暂扣时正确复述每月 150 元和千兆，在撤销预算后正确答出不再限价，询问没有产生需求写入。

**第三阶段计时样本。** 从登记客户定稿开始，首字取首个可播报文本，首帧取 Worker 收到的第一个合成音频帧。单位为毫秒，Token 包含主模型和子模型。两组执行顺序、连接预热及网络波动均会影响读数。每行样本很少，最近秩 P95 等于本行最大值，不能据此推断稳定性能或共享记忆的因果影响。

| 输入 | 路径 | 轮数 | 首字 P50 / P95 | 首帧 P50 / P95 | 主模型输入 / 输出 Token | 子模型输入 / 输出 Token |
|---|---|---:|---:|---:|---:|---:|
| 仅历史 | 直答 | 4 | 196.0 / 232.1 | 679.9 / 1161.4 | 1680 / 52 | 1106 / 86 |
| 仅历史 | 指定工具续答 | 2 | 658.4 / 741.4 | 976.3 / 1041.6 | 1537 / 28 | 1181 / 37 |
| 共享记忆 | 直答 | 4 | 132.3 / 211.7 | 482.6 / 520.3 | 1797 / 41 | 1149 / 86 |
| 共享记忆 | 指定工具续答 | 2 | 696.3 / 934.9 | 1067.0 / 1335.7 | 1677 / 27 | 1250 / 40 |

- **用量与等待** 六轮合计从 5707 增至 6067 Token（+6.3%）。共享记忆组第 3 轮按需请求复用定轮沟通状态任务，仅执行一次，主模型剩余等待约 156 ms，首帧 798 ms。第 6 轮临时请求意图识别，额外等待约 592 ms，首帧 1336 ms。两轮都只续答一次。开放自主选择的前一轮对照中，12 次均直答，故单独指定工具验证链路。正式配置仍由主模型自主选择。
- **定向文本复验** 上述计时后又调整了预算复述与结束对话的提示。单独复验时，主模型明确区分客户预算与报价，客户表示另有安排时礼貌道别。客户要求比较但未指明对象时，意图识别正确，主模型只复述已有条件，仍需改善澄清。此次文本复验未重测语音。尚无真实录音、长通话、浏览器首音与停播的测量结果。
- **第二阶段（2026-12-24）** 已接入[三个角色的模型请求与校验](../apps/voice-agent/src/voice_agent/infrastructure/analysis.py)、[主模型按需工具](../apps/voice-agent/src/voice_agent/interfaces/livekit/scheduled_reply.py)和 [Worker 生命周期](../apps/voice-agent/src/voice_agent/bootstrap/worker.py)。[环境开关](../apps/voice-agent/README.md#可选的主子智能体调度)默认关闭。启用时禁用预生成。
- **第二阶段离线回归** 全量 236 项通过，含本阶段新增 37 项。[LiveKit 会话测试](../apps/voice-agent/tests/integration/test_speech_agent.py)使用模拟转写、模型和音频出口，覆盖直接回答、工具续答、等待期间打断和历史隔离。一次调度开启的模拟 VAD 插话中，从触发到清空音频队列、取消 LLM 和取消 TTS 分别耗时 0.18、0.34、0.42 ms。[Worker 测试](../apps/voice-agent/tests/integration/test_scheduled_worker.py)覆盖启动中关闭、等待主叫时挂断及重复关闭。尚未验证真实供应商工具调用、浏览器首音和停播、回答准确性与模型用量。
- **第一阶段（2026-12-24）** 已实现 [YAML 校验](../apps/voice-agent/src/voice_agent/bootstrap/scheduling.py)、[五类事件与单批工具入口](../apps/voice-agent/src/voice_agent/application/scheduling/call.py)、[DAG 任务复用](../apps/voice-agent/src/voice_agent/application/scheduling/dag.py)、[运行事件](../apps/voice-agent/src/voice_agent/application/scheduling/events.py)及[通话记忆](../apps/voice-agent/src/voice_agent/domain/conversation/memory.py)。使用模拟分析执行器，尚未接入真实子模型、主模型工具和 LiveKit 回调。Worker 继续运行原语音管道。
- **本地回归** 使用模块已有 Python 3.13 虚拟环境运行全量测试，原有 146 项和新增 53 项全部通过。[调度测试](../apps/voice-agent/tests/application/test_call_scheduler.py)覆盖定轮与按需复用、插话取消、延迟提交和挂断清理。[依赖测试](../apps/voice-agent/tests/application/test_dag.py)确认任一必要前置失败即可跳过后继，无需等待其他慢任务。
- **本地耗时抽测** 在同一进程内构造 12 个需求字段、12 条历史、8 条待核对发言，5000 次快照构建的 P50 / P95 为 0.0029 / 0.0032 ms。另按[示例配置](../apps/voice-agent/scheduling.example.yaml)串行模拟 40 通电话，每通 60 轮，剔除最初 200 轮后，2200 次有效发言登记的 P50 / P95 为 0.0100 / 0.0126 ms，结束后无遗留异步任务。两组独立测量，仅统计本机同步操作，不含模型、合成和播放。端到端首音、模型用量和回答准确性仍需在接入后对照验证。
- **需求评审** 已确认混合调度，以及[三个子智能体的触发条件、等待方式和结果有效期](./specs/voice-agent.md#子智能体职责与结果有效期)。
- **事件分发器评审** 对照[通话事件规则](./specs/voice-agent.md#通话事件规则)与[发布、订阅和关闭设计](./architecture/voice-agent.md#通话事件分发器)，核对首句与接通的先后顺序、定轮与按需调用去重、定时任务重叠和重复关闭。
- **内部运行事件** 已确认本期纳入 `speech_interrupted`、`agent_started`、`agent_completed` 和 `agent_failed`，仅用于遥测，按[非阻塞分发方案](./architecture/voice-agent.md#内部运行事件的分发)评审。`agent_timeout` 留到 #10，`context_updated` 待有明确订阅需求时再接入。各事件含义见[运行事件规约](./specs/voice-agent.md#内部运行事件)。
- **调度分工** 已确认[策略控制器与主模型的分工](./architecture/voice-agent.md#策略控制器与主模型的分工)。策略控制器按 YAML 配置安排必做任务，主智能体根据对话内容自主选择可按需调用的子智能体。
- **同轮复用** [复用规则](./specs/voice-agent.md#按需调用与任务复用)与[任务复用设计](./architecture/voice-agent.md#同轮任务复用)已写明相同输入判定、同轮失败不自动重试、单个请求退出与整轮打断的取消范围。
- **配置与注册** 本期由代码注册意图识别、需求分析和沟通状态分析，按[配置规则](./specs/voice-agent.md#子智能体配置规则)用 [YAML](./architecture/voice-agent.md#调度配置与子智能体注册) 编排，统一交给 DAG 调度器执行。
- **后期优化** 通用 LLM 子智能体执行器留待后续评估，目标是仅凭 YAML、提示词和输出格式即可新增分析型子智能体，无需逐个编写执行器。此项不计入 #9 验收。
- **输入输出与模型配置** 前期采用[三个角色的输入输出协议](./specs/voice-agent.md#子智能体输入输出)，按[模型调用方案](./architecture/voice-agent.md#子智能体模型调用)共用轻量模型，各自配置提示词和推理参数。具体模型、温度和输出上限待实测后确定。
- **轻量共享记忆** 已确认将[通话内共享记忆](./specs/voice-agent.md#通话内共享记忆)纳入会话上下文，按角色读取，后台更新。实现后通过[对照测试](./architecture/voice-agent.md#共享记忆对照测试)评估端到端延迟、Token 用量及回答准确性。跨通话记忆仍由 #15 跟踪。
- **DAG 依赖执行** 已确认初期三个子智能体互不依赖，满足各自条件时可并行。配置依赖后，必要前置全部成功就执行后继，失败只影响依赖该结果的分支。
- **工具调用与合并续答** 已确认[主模型每个有效轮次最多主动调用一批分析工具](./architecture/voice-agent.md#主模型回复路径)，可同时请求多项分析。汇总结果后只续答一次，调度器仍按 DAG 执行必要依赖。
- **打断与乱序结果处理** 已确认[被打断轮次的分析结果作废](./specs/voice-agent.md#打断与乱序结果处理)。正常轮次的迟到需求按字段比较来源轮号，允许补充信息，保护新值和撤销记录，见[合并示例](./architecture/voice-agent.md#结果归属与打断)。
- **回复启动时机** 混合调度按[有效轮次确认后启动回复](./specs/voice-agent.md#回复启动时机)的方案执行，保留[流式语音管道](./architecture/voice-agent.md#轮次确认与流式回复)。主模型预生成优化及其专项对照测试留到后期，不计入 #9 验收。
- **验收标准** 由一个主智能体调度多个子智能体，支持接通、客户说话、定时、定轮和挂断五类触发事件，并能配置子智能体串行或并行执行。[GitHub Issue #9](https://github.com/charles-xue/vox-agent/issues/9)

#### ⬜ Issue #10 `[voice-agent]` 实现子智能体超时截断、KV 缓存与降级

- **模块标签** `mod:voice-agent` | **优先级** `P0-blocker` | **开发分支** `agent-timeout-dev`（计划） | **状态** 开放 | **附加标签** `perf`
- **关联文档** [语音规约](./specs/voice-agent.md)、[模块架构](./architecture/voice-agent.md)、[系统概览](./architecture/system-overview.md)
- **验收标准** 支持 **300–500 ms** 超时、KV 缓存和 `backupPrompt` 降级。模拟子智能体延迟 **1 秒** 时，主智能体在 **500 ms** 时自动降级回复，耗时任务转入异步旁路。[GitHub Issue #10](https://github.com/charles-xue/vox-agent/issues/10)

#### ⬜ Issue #11 `[voice-agent]` 为耗时工具调用增加异步垫词

- **模块标签** `mod:voice-agent` | **优先级** `P1-normal` | **开发分支** `tool-progress-prompts-dev`（计划） | **状态** 开放
- **关联文档** [语音规约](./specs/voice-agent.md)、[模块架构](./architecture/voice-agent.md)
- **验收标准** 模拟查单工具耗时超过 **500 ms** 时，先播报简短的查询提示，拿到结果后自然接续。[GitHub Issue #11](https://github.com/charles-xue/vox-agent/issues/11)

---

## Milestone 3: v0.3 - 分层知识工程与策略飞轮闭环（待完成）

**里程碑目标** 在星型调度中接入知识与策略子智能体，支撑通话中的快速知识召回和分阶段策略拼装，并通过离线 LLM-as-a-judge 评估策略效果。[GitHub 里程碑 3](https://github.com/charles-xue/vox-agent/milestone/3)

### 开发节点（Issues）

#### ⬜ Issue #12 `[voice-agent]` 实现三级知识分层与多路召回

- **模块标签** `mod:voice-agent` | **优先级** `P0-blocker` | **开发分支** `layered-knowledge-dev`（计划） | **状态** 开放
- **关联文档** [`specs/voice-agent.md`](./specs/voice-agent.md)、[`architecture/system-overview.md`](./architecture/system-overview.md)
- **验收标准** 内置开源示例知识库，按会话层、AIDA 阶段层与场景层管理知识。关键词检索和向量检索并行执行，并在 **300 ms** 内返回。到达时限时按优先级截断并返回已有结果。[GitHub Issue #12](https://github.com/charles-xue/vox-agent/issues/12)

#### ⬜ Issue #13 `[voice-agent]` 实现策略子智能体与渐进式槽位拼装

- **模块标签** `mod:voice-agent` | **优先级** `P0-blocker` | **开发分支** `sales-strategy-dev`（计划） | **状态** 开放
- **关联文档** [`specs/voice-agent.md`](./specs/voice-agent.md)、[`architecture/system-overview.md`](./architecture/system-overview.md)
- **验收标准** 将销售意图映射到策略和素材。主智能体根据子智能体返回的信号选择模板并逐步填槽，最终提示词只包含当前销售阶段需要的指令。[GitHub Issue #13](https://github.com/charles-xue/vox-agent/issues/13)

#### ⬜ Issue #14 `[voice-agent]` 开发离线策略抽取与 Teacher 模型评测脚本

- **模块标签** `mod:voice-agent` | **优先级** `P1-normal` | **开发分支** `strategy-evaluation-dev`（计划） | **状态** 开放
- **关联文档** [`specs/voice-agent.md`](./specs/voice-agent.md)
- **验收标准** 输入历史通话 JSON，经强推理 Teacher 模型执行 LLM-as-a-judge，自动生成策略命中归因、效果评分与缺口建议报告。[GitHub Issue #14](https://github.com/charles-xue/vox-agent/issues/14)

---

## Milestone 4: v0.4 - 客户记忆、可观测性与开源发布（待完成）

**里程碑目标** 实现客户信息在多次通话间的持久化和回用，提供实时延迟与子智能体信号的可视化，并完善 GitHub 开源发布所需的文档和演示。[GitHub 里程碑 4](https://github.com/charles-xue/vox-agent/milestone/4)

### 开发节点（Issues）

#### ⬜ Issue #15 `[call-control]` 设计客户档案、通话纪要与意向等级持久化接口

- **模块标签** `mod:call-control` | **优先级** `P0-blocker` | **开发分支** `customer-memory-dev`（计划） | **状态** 开放
- **关联文档** [`specs/call-control.md`](./specs/call-control.md)、[`specs/contracts.md`](./specs/contracts.md)、[`architecture/call-control.md`](./architecture/call-control.md)
- **验收标准** 挂断后由 `voice-agent` 通过 Webhook 回传通话纪要，`call-control` 将纪要持久化。再次拨打同一客户时，将相关历史上下文注入 LiveKit Room Metadata。[GitHub Issue #15](https://github.com/charles-xue/vox-agent/issues/15)

#### ⬜ Issue #16 `[dialer-console]` 增加实时延迟瀑布图与子智能体监控

- **模块标签** `mod:dialer-console` | **优先级** `P1-normal` | **开发分支** `latency-waterfall-dev`（计划） | **状态** 开放
- **关联文档** [`specs/dialer-console.md`](./specs/dialer-console.md)、[`specs/contracts.md`](./specs/contracts.md)、[`architecture/system-overview.md`](./architecture/system-overview.md)
- **验收标准** 通过 LiveKit DataChannel 实时展示子智能体信号，以及每轮 VAD、ASR、LLM、TTS 和子智能体耗时（毫秒），并显示端到端 **P50** 和 **P95** 延迟。[GitHub Issue #16](https://github.com/charles-xue/vox-agent/issues/16)

#### ⬜ Issue #17 `[docs]` 记录架构决策、录制演示并完善发布 README

- **模块标签** 跨模块（`docs`） | **优先级** `P0-blocker` | **开发分支** `open-source-release-dev`（计划） | **状态** 开放
- **关联文档** [`README.md`](../README.md)、[`architecture/system-overview.md`](./architecture/system-overview.md)、[`adr/`](./adr/)
- **验收标准** 交付架构决策记录（ADR）。README 包含架构图、一键启动步骤、实测延迟数据表，以及演示打断回滚和实时监控的 GIF。[GitHub Issue #17](https://github.com/charles-xue/vox-agent/issues/17)
