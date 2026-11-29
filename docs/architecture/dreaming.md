---
title: "Dreaming 后台记忆整理"
description: "从项目授权和轮次入队追踪候选提取、周期整理、人工审核与失效。"
---

# Dreaming 后台记忆整理

「琥珀灯塔」项目已有一条确认过的记忆，发布探针代号为 `Gull-Cobalt-47`。几轮讨论之后，团队把探针代号改为 `Gull-Amber-19`。此时如何保存新决定，同时让用户核对它会替换什么？项目启用后台记忆后，Dreaming 可以从已完成轮次提取候选，结合已有笔记提出更新或整理建议。确认建议时，知识库才会应用相关改动。

## 从授权到入队

在 TUI 打开已登记的项目会话，按 `Ctrl+K` 进入「授权设置」。在「项目后台记忆」区域核对模型接收端，勾选「允许发送已完成轮次的片段」，再点「保存后台授权」。项目后台记忆默认关闭，独立于同一界面保存的会话读取授权。服务端通过 `knowledge.manage` 的 `automation` 操作保存项目、接收端和版本。 [知识库界面](../../src/shorekeeper/tui/knowledge.py#L265) · [KnowledgeService](../../src/shorekeeper/core/knowledge_service.py#L211) · [DreamingWorker](../../src/shorekeeper/core/dreaming/worker.py#L210)

```mermaid
flowchart TD
    TUI["TUI 保存项目后台授权"] --> Settings["SQLite：项目、接收端、授权版本"]
    Session["SessionManager：项目运行成功"] --> Queue["SQLite：轮次和有限来源片段"]
    Settings --> Queue
    Queue --> Worker["DreamingWorker：检查授权、领取任务"]
    Worker --> Extract["单轮提取"]
    Worker --> Cycle["到期且项目空闲时周期整理"]
    Extract --> Pipeline["DreamingPipeline：模型调用和来源核对"]
    Cycle --> Pipeline
    Notes["MemoryManager：已确认项目笔记"] --> Pipeline
    Pipeline --> Pending["SQLite：待审核建议和处理进度"]
    Pending --> Review["TUI 审核"]
    Review -->|"确认"| Notes
```

`SessionManager` 在运行开始时记录项目当前授权版本。只有已绑定项目、启动时有可用授权且成功结束的轮次会尝试入队。入队时再次核对授权，按 `run_id` 去重，仅保存限长的用户消息和最终答复，以及会话、运行标识和内容指纹。答复用到个人证据时，仅用户消息可入队。检测到凭证时跳过该轮。队列在本地知识库 SQLite 中保存，调度不依赖前端窗口保持开启。 [会话入队](../../src/shorekeeper/core/session/manager.py#L224) · [轮次入队](../../src/shorekeeper/core/dreaming/worker.py#L260)

## 单轮提取与周期整理

| 路径 | 输入和产物 |
| --- | --- |
| 单轮提取 | 后台领取一条已完成轮次，检索当前项目相关的活动笔记，交给模型提出新建或更新建议。模型可返回空列表。 |
| 周期整理 | 距离上次设定到期点约 24 小时、项目至少空闲 60 秒且有待整理轮次时，后台领取一批资料。模型先提取带来源的观察，再检索已确认的项目笔记，最后提出新建、更新、停用、合并或主题建议。 |

周期整理最多选取二十条轮次，并按 UTF-8 序列化大小控制输入。模型每次调用前复核授权，只能使用已提供的来源标识，工具名单为空。后台检索限定当前项目的活动笔记。配置外部 Embedding 或 Rerank 后，这一步也可能向外部检索服务发送查询和正文，详见[检索配置和数据边界](rag.md#检索配置和数据边界)。 [任务领取](../../src/shorekeeper/core/dreaming/worker.py#L367) · [输入和调用](../../src/shorekeeper/core/dreaming/pipeline.py#L170)

## 审核、提交和失效

`DreamingPipeline` 校验来源标识、候选结构和目标修订。只有助手推断支撑的候选会在理由里标为待核实。后台将候选和处理进度写入同一个 SQLite 事务，候选进入「待审核」。打开条目可查看来源、现有记忆和拟议正文，再确认或拒绝。审核应用目标变更前，再次核对相关记录和修订。如果依赖的笔记已经变更，旧的主题建议无法发布，现有依赖主题也会随笔记修订更新而撤下。 [候选校验](../../src/shorekeeper/core/dreaming/pipeline.py#L108) · [事务提交](../../src/shorekeeper/core/dreaming/worker.py#L442) · [审核事务](../../src/shorekeeper/core/memory/layers/notes.py#L221) · [主题失效](../../src/shorekeeper/core/memory/layers/representations.py#L84)

切换模型接收端后，旧的后台授权停止适用，状态区会提示重新授权。保存变更后的授权时，版本提升，旧版本中待处理、运行中或已提取轮次的队列正文和指纹会被清除。单轮提取与周期整理均结束后，后台也会清理已处理的队列片段。会话原始记录、待审核建议和已确认记忆各自有独立的查看与管理入口。 [授权变更](../../src/shorekeeper/core/dreaming/worker.py#L182) · [队列清理](../../src/shorekeeper/core/dreaming/worker.py#L442) · [会话和记忆](memory.md)

模型超时、索引异常或整批输出无效会在后台状态中留下错误类型。逐轮提取连续三次出错后转入 `dead_letter` 状态。周期任务连续三次出错后结束当前批次的整理并安排下一周期。守护进程重启时，先前未完成的运行状态会复位，依据当前授权继续领取。 [重启恢复](../../src/shorekeeper/core/dreaming/worker.py#L135) · [超时和错误处理](../../src/shorekeeper/core/dreaming/worker.py#L309) · [重试上限](../../src/shorekeeper/core/dreaming/worker.py#L477)

## 复现一次记忆更新

在 ShoreKeeperCode 安装仓库根目录运行 `uv run sk`。需要已[安装依赖并配置可用模型](../guide/README.md)。使用[会话与记忆示例](memory.md#复现记忆恢复)中登记的本地演示项目及「发布探针代号为 Gull-Cobalt-47」项目记忆。

1. 按本页步骤开启该项目的后台记忆，确认状态页显示后台授权已启用。回到会话发送「琥珀灯塔项目已确认，之后的发布探针改用 Gull-Amber-19，原代号 Gull-Cobalt-47 停用。请复述这个决定。」等待本轮成功结束。
2. 按 `Ctrl+K` 打开项目范围的「待审核」。可刷新查看候选，或到「授权设置」查看待处理数和错误状态。候选出现时，打开它核对原句、修订目标和理由。内容符合本次决定时可确认，随后到「记忆」页确认活动正文。候选数量和生成时间由模型输出与队列进度决定。
3. 观察周期整理时，可用真实模型集成测试让临时数据库中的任务到期。测试覆盖项目繁忙时推迟、空闲后处理、建议待审、确认生效和重启后的调度状态。

在仓库根目录执行下列测试。需要先用 `uv sync` 安装依赖。预期三个用例通过，分别核对轮次去重、撤权清理和重启恢复，无需访问模型服务。

```bash
uv run pytest tests/unit/test_memory_worker.py::test_completed_run_is_persisted_once tests/unit/test_memory_worker.py::test_consent_versions_expire_and_clear_queued_input tests/unit/test_memory_worker.py::test_interrupted_tasks_resume_after_restart -q
```

同一目录下可运行真实模型用例。该用例需要在环境变量中配置 `ANTHROPIC_API_KEY`，并让 `SK_EMBEDDING_MODEL` 指向有效的本地 Embedding 模型。条件满足时，预期完成一轮提取和两步周期整理，待审核建议保留来源，只有确认后才写入活动记忆。

```bash
uv run pytest tests/integration/test_s8_memory_worker.py::test_real_model_extracts_and_dreams -q
```

[队列单元测试](../../tests/unit/test_memory_worker.py) · [真实模型用例](../../tests/integration/test_s8_memory_worker.py#L36) · [S8.5 后台整理设计](../stages/s8.5.md#十一dreaming-重构)
