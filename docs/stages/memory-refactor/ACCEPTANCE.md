# 验收方案

本文件用于设计审查和实施验收。各场景使用临时数据库、合成会话内容和独立本地端口。 [阶段主文档](DESIGN.md)

## 一、单元测试与迁移

| 场景 | 验收行为 |
| --- | --- |
| 六类记忆 | 用统一入口保存全部类别，核对范围、类别筛选、编辑及删除。跨范围 ID、错误修订、凭证和非法正文被拒绝。 |
| 写入与去重 | 授权轮次中的用户原文满足条件时产生一条活动记录。重复内容或重放任务不生成新条目。改写断言、规则与冲突进入待审。合并保存所有已核对来源，停用从索引撤下。 |
| 授权与运行 | 项目和个人分别配置，同一轮只进入当前归属范围。授权前或失败、取消的轮次不入队。绑定起点保留。撤权、接收端变化和提交并发时，旧版本任务不能发布。过期输入和终止队列副本清除。 |
| 后台预算与重试 | 周期到期只领取有限条数和字节，繁忙范围延后。模型异常只触发后台错误和退避。部分提交失败时活动数据、建议、审计和成功进度一并回滚。后台操作无外部 Embedding 或 Rerank 调用。 |
| 撤销与硬删除 | 自动新增可撤销为停用。经审核的更新、合并和停用能原子恢复。任一目标后置修订已变化时整笔拒绝。删除清理索引及包含旧正文的动态快照，旧引用不复活，队列不重新生成已明确删除的同来源记录。 |
| 证据预算与权限 | 在真实临时 SQLite 中验证查找、新会话上下文、字节预算、重要项开关和权威引用。撤权和修订变化后已分配编号保持，后续请求不会发送旧正文；其他项目内容不出现在结果中。 |
| 项目会话读取个人记忆 | 准备可区分的个人、项目 A 和项目 B 记忆。在项目 A 会话中验证两个读取开关的四种组合。主动召回和工具检索仅使用开启的范围，始终排除项目 B。保存个人读取关闭后，验证重开会话和重启仍保持关闭。另验证开启个人读取时，该轮自动写入仍只归 A。 |
| 升级与降级 | S8 v0、现状 v1 和全新数据库分别检查；原记录、时间、状态、修订、用户和项目范围、证据指纹、主题归档、待审 ID 及文档引用逐项核对。重复启动无新增记录，故意制造冲突验证事务失败与备份。删除旧向量后从 SQLite 重建，并用备份验证旧版启动。 |

## 二、真实 IPC 与 Textual 验证

- 启动真实 `sk-core`，用原格式 JSON-RPC 请求验证会话、个人与项目记忆、RAG、建议审核、旧源引用与错误语义。旧 TUI 不接收无法编辑的新分类。旧项目自动授权照旧进入待审，个人状态独立。新 TUI 连接旧守护进程时显示升级提示，原有聊天和会话恢复可用。
- 用 Textual Pilot 在常规宽度和 60×22 窄屏走完 Ctrl+K、筛选、回车详情、编辑、确认删除和 Esc 返回；用 Ctrl+O 查原始历史并恢复，用 `/notes` 查看会话笔记和提交局部待审。通过 RAG 页导入外部资料、检索、回查并删除。
- 在 TUI 输入未发送草稿或编辑记忆时，从另一连接制造当前范围与其他项目范围的提交。仅当前可见范围的更新触发通知，焦点、滚动位置和草稿保留。切换会话及断线重连时，丢弃过时回包，已提交变更可重新查询。

## 三、真实模型和终端操作

从仓库根运行 `uv run sk-tui`。前提是完成项目安装、配置可用模型和独立测试环境。使用两个登记项目和一组未绑定会话，测试资料不含真实个人数据。

1. 未开启自动记忆时发送「我长期偏好使用简体中文回复。请复述。」等待完成并确认 Dreaming 无相应任务。开启个人自动记忆并确认接收端，发送同类确定陈述，观察对话先结束、后台后提交、侧栏提示出现。
2. 从 Dreaming 打开变更，核对个人范围、用户原文和来源。新建未绑定会话，用与该偏好相关的问题检查 `[Ek]`、活动记录和来源。关闭个人读取后使用新会话复核，避免同会话历史影响判断。修改一次记忆，验证旧变更无法覆盖该修改。
3. 在项目 A 启用自动记忆，发送「本项目已决定使用发布探针 Gull-Amber-19。请复述。」确认新记录只属于 A。在项目 B 查询，验证 B 无法检索或以引用绕过范围。在 A 的新会话打开会话读取设置，先开启「读取个人记忆与资料」并保留项目读取，验证两种记忆都可查。另开 A 的会话并在首条消息前关闭个人读取，验证只有项目决定可查。
4. 重述同一条决定，确认不会重复新增。提出替代代号并指明旧条目停用，验证高风险建议进入待审。确认后核对新旧记录、来源、停用状态及撤销效果。用于周期整理的真实模型集成用例可令临时数据库到期，以观察周期整理，无需等待整天。
5. 打开 Ctrl+K 验证三页、筛选、来源与 RAG 结果，记住 Ctrl+O 和 `/notes` 的原入口。保持输入草稿时触发后台提示，确认对话仍可用。在收到一个待处理任务后关闭该范围授权，验证后台不提交旧结果，并检查已有变更仍可手工管理。

## 四、命令和记录

以下命令在仓库根执行。需用 `uv sync` 完成依赖安装。本地用例使用临时数据。标记为真实模型的用例需要环境变量中的模型凭证，现有 Anthropic 和本地 Embedding 用例分别依赖 `ANTHROPIC_API_KEY` 与有效的 `SK_EMBEDDING_MODEL`。期望 Ruff、mypy、协议检查和固定评测成功，相关单元与集成测试通过，真模型用例实际执行。

```bash
uv run pytest tests/unit/test_memory_worker.py tests/unit/test_knowledge_access.py tests/unit/test_s85_migration.py tests/unit/test_transcript_memory.py -q
uv run pytest tests/integration/test_s8_knowledge_ipc.py tests/integration/test_s8_knowledge_tui.py tests/integration/test_s8_memory_worker.py -v
uv run ruff check src tests scripts
uv run mypy src
uv run pytest tests/unit -v
uv run pytest tests/integration -v
uv run python scripts/gen_protocol_doc.py
uv run python scripts/gen_protocol_doc.py --check
uv run python scripts/run_evals.py --mode deterministic
```

## 五、实施后的验证记录

在 Windows Python 3.12.10 环境中安装锁定依赖，从仓库根执行。测试进程使用 UTF-8，并清除 `NO_COLOR` 以验证真实终端颜色。测试数据库、模型文件尝试下载目录和终端运行目录都与日常数据分开。

| 验证 | 结果 |
| --- | --- |
| `pytest tests/unit` | 394 项通过，4 项因缺少本地 Embedding 文件跳过。 |
| `pytest tests/integration/test_s8_knowledge_tui.py tests/integration/test_s8_workspace_tui.py` | 12 项通过，2 项依赖模型凭据与本地 Embedding 的测试跳过。通过项包括窄屏切页、项目记忆编辑、个人自动记忆授权、背景通知与撤销、断线恢复。 |
| `pytest tests/integration --ignore=tests/integration/test_s8_knowledge_tui.py --ignore=tests/integration/test_s8_workspace_tui.py` | 39 项通过，2 项依赖模型凭据与本地 Embedding 的测试跳过。通过项包括真实模型的个人原文自动写入及撤销、项目周期整理与待审。 |
| `ruff check src tests scripts`、`mypy src`、协议文档 `--check` | 全部通过。 |
| `python scripts/run_evals.py --mode deterministic` | 28 项通过。 |
| Windows 真实终端 | 使用 `python -m shorekeeper.tui --static-art` 在独立数据目录连接本地守护进程，验证 `Ctrl+K`、Memory/RAG/Dreaming 切换、`Esc` 回到工作区和 `Ctrl+Q` 退出。键盘编辑、授权和变更撤销另由连接真实守护进程的 Textual Pilot 验证。 |

需要本地 Embedding 文件的用例仍待有模型文件时复验。本机连接固定版本模型下载地址超时，保留已通过的词法检索、外部检索测试和真实模型后台记忆结果。

## 六、长任务与中断续接

使用同一 Windows Python 3.12 环境，以 `python -X utf8 -m pytest` 从仓库根运行测试。真实模型使用已有的模型配置，测试仅提交临时文件内容。TUI 验收使用独立端口、独立会话目录和真实守护进程。

| 验证 | 结果 |
| --- | --- |
| 主 Agent 默认步数 | 真实模型依次读取 21 个相互指向的临时文件，第 22 步返回尾文件的校验码。 |
| `tests/integration/test_run_e2e.py` | 真实模型在两步上限内读取第一个文件并报告已读取的数字，第二步未调用工具。普通读取任务成功。 |
| `tests/integration/test_s75_tui_resume.py` | 真实守护进程和 Textual Pilot 验证重启续接，以及 `Ctrl+X` 中断后恢复输入并在原会话继续。 |
| 两步预算的终端交互 | Textual Pilot 验证阶段答复和「已达到步数上限，本轮未完成」提示保留在对话区，在同一会话可追问已读结果。 |
| 单元回归 | `pytest tests/unit` 共 398 项通过，4 项依赖本地 Embedding 的测试跳过。 |
| 集成回归 | `pytest tests/integration` 一次通过 49 项，4 项跳过。3 项启动握手超时的用例随 `test_daemon_startup.py` 单独复测通过。记忆 IPC 的重启断线用例也单独复测通过。最终 53 项已有通过记录，跳过项均需本地 Embedding。 |
| 静态检查与固定评测 | Ruff、mypy、协议文档校验通过，固定评测 28 项全部通过。 |

## 七、PR #9 记忆与界面专项复验

在 Windows Python 3.12 锁定环境中，从专项工作区根目录执行下列命令。Textual 测试连到真实守护进程，各用例使用隔离的用户目录。资料用例通过 `SK_EMBEDDING_MODEL` 使用固定版本的本地 ONNX 模型，并通过环境变量使用有权限的模型接收端。

| 验证命令 | 结果 |
| --- | --- |
| `python -X utf8 -m pytest tests/unit/test_memory_refactor.py tests/unit/test_s85_migration.py tests/unit/test_memory_worker.py tests/unit/test_knowledge_access.py tests/unit/test_transcript_memory.py -q` | 38 项通过。覆盖历史库索引冲突回滚及备份、缺失索引重建、来源修订、后台授权、作用域及经人工更正后删除的重放。 |
| `python -X utf8 -m pytest tests/integration/test_s8_knowledge_tui.py -q` | 11 项通过。包含 Memory、RAG、Dreaming 切换、项目资料导入移除、用真实 Embedding 检索，以及从真实模型答复打开资料的文件和行号。 |
| `python -X utf8 -m pytest tests/integration/test_s8_knowledge_tui.py::test_terminal_configures_personal_dreaming -q` | 1 项通过。在 asyncio 调试模式下确认个人授权，关闭后从界面查看「先前的后台授权」，验证旧 IPC 响应保留原字段并可手工审核。 |
| `python -m ruff check src tests scripts`、`python -m mypy src`、`python -X utf8 scripts/gen_protocol_doc.py --check` | 全部通过。IPC 请求和响应的顶层模型沿用原契约。 |

本次新增的替换记录指纹从使用该版本编辑记忆时开始保存。已编辑且没有旧正文记录的历史条目无法补算旧指纹。

## 八、本地索引与运行收尾专项复验

| 验证命令 | 结果 |
| --- | --- |
| `python -X utf8 -m pytest tests/unit/test_s85_rag.py tests/unit/test_s85_retrieval.py tests/unit/test_s8_memory_store.py -q -s` | 固定版本本地 ONNX 模型下 14 项通过。标注召回 18/18，两条无关查询无命中，旧向量集合可重建并保持活动引用。 |
| `python -X utf8 -m pytest tests/unit/test_tui_app.py tests/integration/test_s75_tui_resume.py::test_tui_continues_after_no_progress -q` | 15 项通过。真实模型连续遇到无进展结果时收尾，TUI 显示中文原因并保留阶段答复，同一会话继续使用已有工具结果。 |
| `python -X utf8 -m pytest tests/integration/test_s8_knowledge_ipc.py -v` | 集成分支完整批次中本文件 7 项通过。真实模型分别返回资料和长期记忆引用。通过引用可查看原文，会话、事件与完整 Trace 中均未出现测试用的检索原文。 |
| `python -X utf8 -m pytest tests/unit/test_tracing_provider.py -q` | 5 项通过。核对 Trace 快照保留普通消息，排除明文和加密推理块，模型续调使用的原消息保持完整。 |
| `python -X utf8 -m shorekeeper.tui --static-art` | 在隔离目录的 Windows 终端启动并连接真实守护进程。按 `Ctrl+K` 打开 Memory，切到 RAG、Dreaming，查看自动记忆入口，再按 `Esc` 返回和 `Ctrl+Q` 退出。守护进程正常停止。 |

## 九、DeepSeek Chat Completions 专项验收

用真实 DeepSeek 服务检查带工具的推理回传、会话重开、压缩检查点和授权证据的留存边界。使用临时会话和合成资料，凭证通过 `DEEPSEEK_API_KEY` 提供。 [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)

在 PR #9 的现有 Worktree 根目录使用 Windows Python 3.12.10，运行 `python -X utf8 -m pytest tests/integration/test_run_e2e.py::test_deepseek_thinking_resumes_and_compacts -q`。官方 `deepseek-flash` 用例通过。首次无证据的最终答复保留 `reasoning_content` 供重开回传，文件工具续调正常，写入压缩检查点后能够继续对话并引用授权记忆。授权记忆原文未写入历史或 Trace，含证据的内部推理没有写入会话历史。

独立协议探查中，`deepseek-flash` 在同轮工具续调和下一轮缺少推理字段时也返回 HTTP 200。本项目按文档回传已有且可留存的推理。旧记录与受保护轮次可能没有该字段，这些记录在上述真实场景可以继续使用。未调用其他 DeepSeek 模型。 [工具调用的推理字段](https://api-docs.deepseek.com/guides/thinking_mode/#tool-calls)

按 Issue #8 的需求表核对统一长期记忆、作用域与来源、Dreaming 分级写入及撤销、独立 RAG、三页 TUI 和历史库迁移。原有专项和上一轮完整回归记录见上文，本轮只复验独立审查触及的运行和隐私路径。 [需求表](REQUIREMENTS.md) · [Issue #8](https://github.com/xushen666/ShoreKeeperCode/issues/8)

## 十、最终集成验收

PR #9 的 `c1d1d4d` 合入 `main` 的 `9bf64a1` 后保留 SDK 延迟加载和 DeepSeek 推理回传。Windows CPython 3.12.10 本机验收使用了同一目录树的集成提交 `1ddc0be`、锁定依赖、固定版本本地 ONNX 模型和独立测试目录。

| 检查 | 实际结果 |
| --- | --- |
| `python -X utf8 -m pytest tests/unit -q --tb=short -p no:cacheprovider` | 418 项通过，零跳过。 |
| Ruff、mypy、IPC 协议检查、actionlint | 通过。 |

首次完整集成测试有 60 项通过、2 项失败，固定评测为 28/28。对失败场景的定向复验保留原有断言，验证真实会话答复、历史、事件和 Trace，以及 Anthropic 格式的周期整理。DeepSeek 官方 Chat Completions 的周期整理也单独通过。合成旧索引测试确认 v1 迁移不会复制敏感引用，已有 v2 引用回读同样受到检查。完整复验和 GitHub 状态见 [S16 阶段记录](../s16.md)。

提交 `22330c8` 的本机复验通过 419 项单元测试和 28 项固定评测。完整集成测试 62 项通过、1 项失败，全部实际执行。GitHub 五组跨平台 CI 和使用真实模型的五组 Agent Review 均成功。 [跨平台 CI](https://github.com/xushen666/ShoreKeeperCode/actions/runs/48265529777) · [Agent Review](https://github.com/xushen666/ShoreKeeperCode/actions/runs/48265523534)

失败用例为 `test_real_model_automatically_saves_exact_preference`。在个人自动模式中，候选正文与用户原文一致，待审队列有一条建议，活动记录为空。失败库未保存当次模型给出的字符区间。修复后由程序定位单一来源中的唯一原文片段，再按原有句界和写入条件复核。该用例继续作为 Issue #8 的合并条件。
