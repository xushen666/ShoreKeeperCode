# S8.6 · 现有前端与协议审查

审查基线为 `codex/stage-s8.5` 的 `1a3b968`。核对了仓库约定、运行手册、生成的协议文档、阶段记录和下列源码。 [README](../../../README.md) · [RUNBOOK](../../../RUNBOOK.md) · [WIRE_PROTOCOL](../../../WIRE_PROTOCOL.md) · [S7.5](../../stages/s7.5.md) · [S8](../../stages/s8.md) · [S8.5](../../stages/s8.5.md)

## 客户端和传输

| 范围 | 当前行为 | 源码 |
| --- | --- | --- |
| 运行环境 | Python 3.12，锁定 Textual 8.2.8。安装后提供 `sk-core`、`sk`、`sk-tui`。运行手册使用 TCP 回环地址，README 的系统要求列出 macOS 和 Linux。 | [pyproject.toml](../../../pyproject.toml#L51) · [uv.lock](../../../uv.lock#L1492) |
| TUI 入口 | 读取配置和文件日志，启动 `ShoreKeeperTuiApp`。使用 `--replay RUN_ID` 可进入指定运行的回放视图。 | [tui/__main__.py](../../../src/shorekeeper/tui/__main__.py#L32) |
| CLI 入口 | 提供 `ping`、`run`、`chat`、`core` 和 `trace`，用于连通检查、脚本调用和调试。 | [cli/main.py](../../../src/shorekeeper/cli/main.py#L17) |
| `SocketClient` | 建立 TCP 连接，一行一条 JSON-RPC 或推送消息，用请求 ID 分发响应，异步调用事件处理函数。连接中断会终止等待响应的请求。 | [socket_client.py](../../../src/shorekeeper/core/transport/socket_client.py#L22) |
| 事件与恢复 | TUI 全局订阅一组主题，在客户端按 `session_id`、`run_id` 和父运行筛选。打开会话期间缓存到达事件，用历史快照恢复消息、会话状态和待处理审批。断线清理当前视图，连通后回到会话选择。 | [历史恢复](../../../src/shorekeeper/tui/app.py#L943) · [连接与分发](../../../src/shorekeeper/tui/app.py#L1206) |
| 隐私 | `knowledge.manage` 与 `session.get_history` 的 `private=True` 控制协议跟踪中的内容隐藏。工作区归属、会话授权、证据版本和来源校验仍由 Core 执行。独立 GUI 应继续使用本机回环连接。 | [注册](../../../src/shorekeeper/core/app.py#L403) · [传输日志](../../../src/shorekeeper/core/transport/socket_server.py#L161) · [工作区核对](../../../src/shorekeeper/core/app.py#L173) |

`session.send_message` 的响应等待 Core 完成当前运行，流式内容经服务器推送先到达客户端。不能用 RPC 响应到达的时间表示运行开始。指定运行回放与实时订阅为两种入口，后者现有接口没有续传游标。 [发送消息](../../../src/shorekeeper/core/app.py#L215) · [订阅和回放](../../../src/shorekeeper/core/app.py#L270)

## 当前交互与设计接入

| 功能 | 当前前端与 Core 能力 | S8.6 设计处理 |
| --- | --- | --- |
| 项目与会话 | 连接后显示项目选择或会话选择。支持项目注册、切换、旧会话归入项目、会话列表、关闭和重新打开。打开聊天时挂载大型 ShoreKeeperCode 标识。 [项目](../../../src/shorekeeper/tui/app.py#L803) · [会话](../../../src/shorekeeper/tui/app.py#L870) | 直接进入会话工作台，按需选择工作区或恢复历史，在工作台显示当前项目、会话和连接状态。保留现有快捷键的可达入口。 |
| 输入与命令 | 多行 `ChatTextArea` 处理 Enter 提交和组合键换行。已有 Slash 补全、`/compact`、`/knowledge`、项目会话的 `/notes` 和已发现 Skills。 [输入](../../../src/shorekeeper/tui/app.py#L397) · [命令](../../../src/shorekeeper/tui/app.py#L664) | 命令面板统一展示快捷入口与现有命令，保留多行草稿；忙碌、断线、关闭、待审批都显示各自的操作状态。 |
| 流文本、Markdown、来源 | `LLMStreamBlock` 在收到 token 时累积正文，在非 token 边界定稿为 Markdown。引用作为独立可选列表进入知识来源面板。 [流组件](../../../src/shorekeeper/tui/app.py#L71) · [事件处理](../../../src/shorekeeper/tui/app.py#L1314) | 流式片段放在当前回复，引用可用键盘打开，结束后保留代码块及其横向滚动。 |
| 工具结果 | 用 `tool_use_id` 关联开始、完成和失败事件。折叠行显示工具摘要、状态和耗时，当前详情由点击展开。 [组件](../../../src/shorekeeper/tui/app.py#L98) · [关联](../../../src/shorekeeper/tui/app.py#L1404) | 让详情可聚焦和键盘操作；将输入、结果和错误放到对应工具项。 |
| 审批 | 一个 `PermissionSelect` 处理一次工具请求，支持本次允许、始终允许、本次拒绝、始终拒绝。用 `permission.respond` 提交，权限事件再更新界面。 [选择器](../../../src/shorekeeper/tui/app.py#L164) · [提交](../../../src/shorekeeper/tui/app.py#L1134) | 保留请求归属、选项语义和明确选择。提交中的请求只显示等待，收到事件后更新结果。待审批恢复仍使用会话快照。 |
| 活动、任务、子 Agent | 已有 Run、Step、工具和 Subagent 事件。TUI 把步骤、子 Agent 起止、日志、用量和结果插到对话滚动区。计划工具记录由 Core 内部管理，现有注册表没有任务计划查询或更新接口。 [事件类型](../../../src/shorekeeper/core/bus/events.py#L14) · [界面分发](../../../src/shorekeeper/tui/app.py#L1349) · [任务工具](../../../src/shorekeeper/core/tools/builtin/task_list.py) | 用同一运行摘要收纳观察事件，展开查看步骤和工具，提供独立调试详情。计划区域仅呈现已有数据，结构化可编辑计划作为后续协议候选。 |
| Token 和模型 | Core 发布 `llm.usage`、`llm.model_selected`。TUI 使用前者显示输入、输出、缓存与上下文比例，未订阅后者。 [用量渲染](../../../src/shorekeeper/tui/app.py#L1450) · [事件字段](../../../src/shorekeeper/core/bus/events.py#L92) | 状态栏可消费既有模型事件；切换模型和权限模式需先明确运行范围、并发与持久化语义。 |
| 取消、文件和 Diff | Core 注册表没有独立的运行取消、工作区文件浏览或结构化 Diff 方法。会话关闭是会话生命周期操作。 [协议注册](../../../src/shorekeeper/core/app.py#L403) · [会话关闭](../../../src/shorekeeper/core/session/manager.py#L303) | 原型标示所需能力；工作区边界和审批由 Core 校验。取消、文件树和 Diff 均列入协议评估，分别验证多客户端并发、路径范围和变更来源。 |
| Skills、MCP 和设置 | TUI 可发现 Slash Skills，Core 在运行时注册工具和 MCP；当前 IPC 没有运行态 MCP 启停或服务管理入口。 [Skill 发现](../../../src/shorekeeper/tui/app.py#L664) · [工具注册](../../../src/shorekeeper/core/runner.py#L91) · [协议注册](../../../src/shorekeeper/core/app.py#L403) | 原型设置展示可用交互和状态；服务管理能力等需求在 Step 3 单独评估。 |

现有前端状态、请求与渲染主要集中在 `ShoreKeeperTuiApp`，知识操作集中在 `KnowledgeScreen`。后续实现可将会话与运行事件归属、审批请求状态和各视觉组件分别验证。Python 客户端可以共享现有 `SocketClient`，选用 JavaScript/Rust 时共享协议契约和验证样例，各端自行维护 TCP 连接。 [应用状态](../../../src/shorekeeper/tui/app.py#L619) · [知识面板](../../../src/shorekeeper/tui/knowledge.py#L123)

## Memory、RAG 和 Dreaming

现有 `Ctrl+K` 打开 `KnowledgeScreen`。未归入项目的会话开始时不选作用域，用户须明确选择个人范围后加载列表。会话可分别授权项目、个人和重要偏好预加载。授权绑定当前模型接收端，变更后按 Core 返回的状态重新展示。项目后台自动化另外授权。 [界面请求](../../../src/shorekeeper/tui/knowledge.py#L306) · [授权状态](../../../src/shorekeeper/tui/knowledge.py#L414) · [授权存储](../../../src/shorekeeper/core/access.py#L28)

| 范围 | 当前能力 | 原型与实现边界 |
| --- | --- | --- |
| L4 Transcripts | 会话历史搜索只接受项目范围，要求会话拥有项目授权，默认查询本会话。协议可以明确传入最多 8 个会话，结果每页最多 20 条，后台核对归属及可见运行。当前 TUI 没有跨会话选择。 [请求字段](../../../src/shorekeeper/core/bus/commands.py#L173) · [校验](../../../src/shorekeeper/core/knowledge_service.py#L192) · [TUI 查询](../../../src/shorekeeper/tui/knowledge.py#L593) | 搜索和回读为只读流程；新增显式选择会话的界面即可使用已有参数。回读和引用失效要显示可区分状态。 |
| L3 Memory Notes | 支持事实、决定、偏好和经验的列表、保存、修订和删除，编辑已存在记录需要预期修订号；选定项目会话笔记可以生成候选。 [服务](../../../src/shorekeeper/core/knowledge_service.py#L210) · [会话笔记候选](../../../src/shorekeeper/core/knowledge_service.py#L322) | 来源与修订放入详情；审核发布和直接人工编辑分别显示；仅偏好可标记重要。 |
| L2 Memory Representations | 有主题列表及依据认定、停用、删除和主题候选创建。主题候选保留具体来源记录和修订，来源变化会使旧主题失效。现有 TUI 支持主题列表、停用和删除，未直接接入 `propose_theme`。 [服务](../../../src/shorekeeper/core/knowledge_service.py#L132) · [主题操作](../../../src/shorekeeper/core/knowledge_service.py#L229) · [失效机制](../../stages/s8.5.md#73-失效机制必做) | 以主题、关联笔记、失效理由与当前状态组织内容；手工主题候选可直接复用已有服务。 |
| L1 Injected Context | 从有权访问的活动偏好中选择最多 2 条标为重要的记录。已有授权和选择逻辑，公开 IPC 目前只返回授权选项。 [预加载选择](../../../src/shorekeeper/core/memory/layers/injected_context.py#L19) · [状态字段](../../../src/shorekeeper/core/knowledge_service.py#L155) | 首先展示会话授权及选择依据。若要展示某次运行实际注入的记录和预算，需要只读数据契约与权限检查。 |
| RAG 文档 | 支持导入、查询/列表、来源、按修订移除、重建索引。同一规范路径的文件内容变化后，重新导入保留 ID 并更新修订。内容相同时返回现有记录，项目路径受实际工作区约束。 [服务](../../../src/shorekeeper/core/knowledge_service.py#L245) · [存储](../../../src/shorekeeper/core/rag/pipeline.py#L45) | 给资料独立入口，区分文档修订和索引状态。将引用定位到对应资料片段，索引未就绪时显示服务返回的状态和重建入口。 |
| Dreaming | 项目自动化状态包含开关、接收端、授权版本、待处理数、运行中、下次检查和错误。候选含当前内容与建议内容，可批量确认或拒绝。编辑后单独确认，状态更新以服务校验结果为准。 [状态字段](../../../src/shorekeeper/core/dreaming/worker.py#L71) · [审核协议](../../../src/shorekeeper/core/knowledge_service.py#L297) · [TUI 审核](../../../src/shorekeeper/tui/knowledge.py#L690) | 过滤待审、提供前后内容比较和来源；挂起时显示待处理和下次检查。最近执行时间、手动重试和按次运行历史需要后续数据契约。 |

## 验证范围

仓库现有真实后台集成用例覆盖 Textual Pilot 的窄窗键盘导航、显式个人范围、项目注册和切换、会话状态恢复、IPC 作用域隔离和知识修订。窄窗用例先以 100 × 38 注册项目和新会话，调整到 60 × 22，再通过快捷键、Tab、Enter、Escape 检查导航可达和原会话恢复。 [窄窗用例](../../../tests/integration/test_s8_knowledge_tui.py#L46) · [工作区](../../../tests/integration/test_s8_workspace_tui.py#L51) · [会话](../../../tests/integration/test_s75_tui_sessions.py#L45) · [知识 IPC](../../../tests/integration/test_s8_knowledge_ipc.py#L31)

Windows 离线测试未进入 pytest。默认缓存访问受限，独立临时虚拟环境也缺少锁定的 `chromadb==1.5.9` Windows 安装包。Windows 的 `uv` 首次检查影响了仓库内的 Linux 虚拟环境，已在 Ubuntu WSL 用原 Python 3.12.3 运行 `uv sync --offline --locked` 恢复，安装 106 项锁定依赖，锁文件无改动。

| 已执行的检查 | 实际结果 |
| --- | --- |
| Ubuntu WSL，使用仓库恢复后的 `.venv/bin/python -m pytest -p no:cacheprovider` 同时执行 `tests/unit/test_tui_app.py::test_tui_starts_with_session_picker` 与 `tests/integration/test_s8_knowledge_tui.py::test_terminal_navigates_knowledge_with_keyboard_in_small_window` | 终端会话选择器启动通过。窄窗用例在启动后台时超过测试等待期限 20 秒，运行结果为 1 项通过、1 项失败。 |
| Ubuntu WSL，使用 Linux 文件系统上的独立环境，运行 `env UV_PROJECT_ENVIRONMENT=/tmp/shorekeeper-s86-audit-linux /home/lx/.local/bin/uv run --offline --locked pytest -p no:cacheprovider tests/integration/test_s8_knowledge_tui.py::test_terminal_navigates_knowledge_with_keyboard_in_small_window -q` | 1 项通过，耗时 14.47 秒。实际启动 Core，注册项目并创建会话，缩小窗口后通过键盘切换知识库、授权和搜索，最后返回原会话。 |

验证覆盖 WSL 下 Textual 的虚拟终端。Windows Terminal 的真实字体和终端图像协议、模型回复及新设计的真实 IPC 实现留到对应开发验收。
