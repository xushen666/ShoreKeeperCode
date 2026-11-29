---
title: "技术架构"
description: "从一次 Agent 运行出发，顺着入口、模块和数据读源码。"
---

# 技术架构

先在 [架构总览](overview.md) 找到三个进程入口，再打开 [一次运行经过什么](runtime.md)。每篇可以独立阅读。手边有工作台时，用同一个临时项目跑示例，保留会话 ID 和运行 ID，方便在后续章节核对。

| 你遇到的问题 | 可以接着读 |
| --- | --- |
| 一次调用怎么从终端到模型 | [架构总览](overview.md)、[运行链路](runtime.md)、[模型适配](llm.md) |
| 日志为什么能实时显示，断开以后怎么恢复 | [IPC 与事件](ipc-and-events.md)、[终端工作台](tui.md)、[会话与上下文](session-and-context.md) |
| 为什么工具等待我确认，拒绝后模型收到了什么 | [工具与权限](tools-and-permissions.md) |
| 项目决定写到哪里，回答的引用怎么回查 | [记忆](memory.md)、[RAG](rag.md)、[Dreaming](dreaming.md) |
| 如何把任务分给几个角色，怎么增加自己的工具 | [多 Agent](multi-agent.md)、[扩展机制](extensibility.md) |
| 一次失败从哪里开始排查 | [可观测性](observability.md) |

安装和操作见 [用户指南](../guide/README.md)，实现扩展见 [开发指南](../development/README.md)。完整消息格式由 [IPC 协议](../../WIRE_PROTOCOL.md) 提供。要了解为什么改成当前结构，可从 [改造路线](../roadmap.md) 进入对应阶段。
