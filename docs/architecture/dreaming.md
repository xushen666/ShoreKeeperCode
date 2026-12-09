---
title: "Dreaming 后台记忆整理"
description: "从个人或项目授权追踪轮次入队、分级写入、周期整理和撤销。"
---

# Dreaming 后台记忆整理

「琥珀灯塔」项目启用自动记忆后，你可以在对话里说「本项目已决定使用发布探针 Gull-Cobalt-47」。Dreaming 会在这轮结束后处理。它可以直接保存能从用户原文核实的低风险新增。以后更改探针代号时，更新建议会留在待审列表，供你核对新旧内容和来源。

## 从授权到入队

按 `Ctrl+K` 打开 Dreaming，选择「个人范围」或「项目范围」。核对模型接收端，点击「启用自动记忆」，阅读发送范围后再点一次确认。两个范围默认关闭。旧的项目授权保留待审模式，重新确认后才会自动写入。聊天会话的读取范围在「授权设置」中单独保存。 [终端界面](../../src/shorekeeper/tui/knowledge.py) · [DreamingWorker](../../src/shorekeeper/core/dreaming/worker.py)

```mermaid
flowchart TD
    TUI["Dreaming 页确认接收端"] --> Settings["SQLite：范围、接收端、授权版本、模式"]
    Session["SessionManager：成功轮次"] --> Queue["SQLite：限长用户原文"]
    Settings --> Queue
    Queue --> Worker["DreamingWorker：检查授权、领取任务"]
    Worker --> Extract["单轮提取"]
    Worker --> Cycle["周期整理"]
    Extract --> Pipeline["DreamingPipeline：候选与来源核对"]
    Cycle --> Pipeline
    Notes["MemoryManager：同范围的活动记忆"] --> Pipeline
    Pipeline -->|"可核对的低风险新增"| Notes
    Pipeline -->|"更新、合并、停用或需确认"| Pending["待审核建议"]
    Pending -->|"用户确认"| Notes
    Notes --> Changes["已应用变更"]
    Changes -->|"核对修订后撤销"| Notes
```

`SessionManager` 在运行开始时记录当时的会话归属和后台授权版本。绑定项目的轮次使用该项目范围，未绑定的轮次使用个人范围。成功结束后，后台队列按 `run_id` 去重，只保存最多 4 KiB 的本轮用户原文以及定位和内容指纹。入队前对完整用户消息检查凭证。助手回复、工具结果和历史消息不进入该队列。 [会话入队](../../src/shorekeeper/core/session/manager.py) · [队列实现](../../src/shorekeeper/core/dreaming/worker.py)

队列和授权的写入在线程中完成，事务提交后通过守护进程的事件循环通知 Dreaming。守护进程启动时也会直接检查已保存的任务。

## 单轮提取与周期整理

| 路径 | 输入和产物 |
| --- | --- |
| 单轮提取 | 领取一条已完成轮次，结合该范围的相关活动记忆，生成新增或更新候选。 |
| 周期整理 | 约每 24 小时检查一次，范围空闲至少 60 秒时处理。每批最多二十轮，只调用模型一次，可提议新增、更新、合并和停用。没有新轮次时，只在本地检查是否有过期记忆需要审核。 |

后台在 SQLite 中选取相关记忆，将原文和候选记忆放进有字节预算的模型请求。模型工具名单为空。Anthropic 格式和 DeepSeek 官方 Chat Completions 的后台请求关闭思考模式，将 2,048 个输出 token 留给结构化候选。每次发送前复核授权，整体输出结构、来源或目标修订无效时按失败处理。后台检索本身不调用外部 Embedding 或 Rerank。已经保存的条目仍可能在前台检索和重建索引时发送给这些服务。 [候选生成](../../src/shorekeeper/core/dreaming/pipeline.py) · [检索配置和数据边界](rag.md#检索配置和数据边界) · [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)

## 审核、提交和失效

- 个人与项目分别保存授权。低风险新增要求能够逐字核对用户原文且语义明确。重复正文跳过。改写后的结论、经验、规则、冲突、覆盖、合并和停用进入「待审核」。
- 打开建议可以查看已有记录、来源和拟议内容。确认时复核目标修订，拒绝则保留原有记忆。自动应用的操作和已审核变更可在「已应用变更」查看。撤销前会检查目标是否仍在该次变更后的修订。
- 提交在一个 SQLite 事务内更新记忆、建议、变更记录和队列进度。关闭后台授权或接收端变化后，未提交的旧结果失效，旧队列正文和指纹清除。已保存记忆和待审稿仍可管理。旧授权下生成的建议详情显示「先前的后台授权」，用户仍可按当前修订审核。单轮和周期处理完成后也会清理队列片段。
- 后台报错会登记错误类型并退避重试。提取连续三次失败后不再重试该提取任务。周期任务连续三次失败后安排下一周期。守护进程重启会复位尚在运行的队列项。 [事务与重试](../../src/shorekeeper/core/dreaming/worker.py) · [审核与撤销](../../src/shorekeeper/core/memory/store.py)

## 复现一次记忆更新

在仓库根目录运行 `uv run sk`。需要先安装依赖并配置可用模型。使用[会话与记忆示例](memory.md#复现记忆恢复)的合成项目和探针代号。

1. 为项目开启自动记忆。在项目会话发送「本项目已决定使用发布探针 Gull-Cobalt-47。请复述。」后台识别为可核对的新增时，Memory 页可查看已保存条目。
2. 发送「本项目已决定将发布探针改为 Gull-Amber-19，旧代号 Gull-Cobalt-47 停用。请复述。」从 Dreaming 的「待审核」打开建议，确认来源、目标及拟议正文。确认后到 Memory 查看结果。
3. 从「已应用变更」选择要撤销的记录。若目标在应用后没有再修改，撤销会恢复相应记录状态。界面可能需要等待后台处理或刷新列表。

在仓库根目录、完成 `uv sync` 后运行下列测试。单元测试覆盖授权、重启、字节预算和本地过期处理。真实模型用例使用合成资料。Anthropic 兼容用例通过 `ANTHROPIC_API_KEY` 验证周期整理、个人自动写入和撤销，DeepSeek Chat Completions 用例通过 `DEEPSEEK_API_KEY` 验证周期整理。

```bash
uv run pytest tests/unit/test_memory_worker.py -q
uv run pytest tests/integration/test_s8_memory_worker.py -q
```
