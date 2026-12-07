# VoxAgent 本地研发与规约文档索引（SDD）

> 说明：`docs/` 为本地工程与规约目录（已纳入 `.gitignore`），采用 **SDD（Spec-Driven Development，规范驱动开发）** 模式组织。任何模块功能编码或契约调整前，请先更新对应 Spec。

## 目录结构与职责

```text
docs/
├── README.md                            # 文档总览与索引（本文件）
├── milestones.md                        # 里程碑目标、Issue 拆解与进度跟踪（原 milestone-1 迁移）
├── contributing.md                      # 研发协作规范：{feature}-dev 分支命名、DDD 业务命名、Commit 与验收流程
├── agents.md                            # AI Coding Agent 协作上下文与架构红线约束
├── architecture/
│   ├── m1-overview.md                   # Milestone 1 全链路架构、交互时序、技术选型与 1s 延迟预算
│   └── issue-2-call-control.md          # Issue #2 通话控制服务（call-control）架构与分步开发方案
├── adr/
│   └── 001-infra-and-ddd-naming.md      # ADR-001：DDD 业务模块命名、Monorepo 边界与本地 LiveKit 容器网络决策
└── specs/
    ├── m1-contracts.md                  # 跨三端核心契约：HTTP 接口、LiveKit Room Metadata、实时字幕协议
    ├── issue-1-infra.md                 # [已完成] Issue #1 基础环境与目录初始化方案（原 issue-1-plan.md 迁移）
    ├── issue-2-call-control.md          # [待实施] Issue #2 通话控制服务（call-control）模块规约
    ├── issue-3-voice-agent.md           # [待实施] Issue #3 实时语音对话代理（voice-agent）模块规约
    └── issue-4-dialer-console.md        # [待实施] Issue #4 拨号与字幕控制台（dialer-console）模块规约
```

## SDD 开发准则速查

1. **契约先行**：跨 `call-control`、`voice-agent`、`dialer-console` 的接口、Metadata 字段或字幕消息变更，必须先修改 [`specs/m1-contracts.md`](./specs/m1-contracts.md)。
2. **一节点一分支一规约**：按 [`contributing.md`](./contributing.md) 创建 `{feature}-dev` 分支，先完善对应 `specs/issue-x-*.md` 并确认验收标准，再编写实现代码与测试。
3. **业务语义命名**：`apps/` 下的一级模块及内部包名均以业务领域（Bounded Context）命名，严禁使用 `java-control`、`python-agent` 等语言/技术栈前缀。
