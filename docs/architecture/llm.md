---
title: "模型连接与流式工具回合"
description: "沿一次只读任务理解模型协议选择、流式响应、工具回合、超时和用量。"
---

# 模型连接与流式工具回合

让 Agent 用 `read_file` 打开 `pyproject.toml`，再报告项目名称。终端会先显示模型和工具活动，随后才给出答案。`AgentLoop` 将一次任务拆成多个模型调用。模型可以请求工具，运行时执行请求，再把结果送回下一次调用。

## 守护进程选择模型

`CoreApp` 启动时加载配置，`AgentRunner` 按本轮需要通过 `create_llm_provider` 建立客户端。显式的 `llm.provider` 优先。设置为 `auto` 时，系统先看模型名称前缀，再看服务地址和相关环境变量。普通主运行使用配置的默认模型，子 Agent 可按角色配置选择模型。 [配置加载](../../src/shorekeeper/core/config.py#L114) · [模型工厂](../../src/shorekeeper/core/llm/factory.py#L31) · [子 Agent 模型](../../src/shorekeeper/core/subagent/tool.py#L219)

| 协议 | 配置和请求方式 |
| --- | --- |
| Anthropic | `SK_LLM_PROVIDER=anthropic`。通过 Messages 流式接口发送内部消息块与工具定义。系统提示词和工具定义末尾可带临时缓存标记。 |
| OpenAI 兼容 | `SK_LLM_PROVIDER=openai_compatible`。适配器把内部消息和工具转换成 Chat Completions 结构，按响应增量组装文本、工具名称和参数。 |

模型适配器在构造客户端或发送请求时加载对应的 SDK。查询模型接收端、检查凭证和启动没有模型凭证的守护进程时，均无需加载 SDK。

DeepSeek Chat Completions 的工具请求使用 `reasoning_content` 回传已有推理。同轮工具续调使用模型返回的原字段。没有注入检索证据的轮次会保留模型实际返回的推理，供恢复会话时回传。收到检索证据后的推理只留在当轮，Trace 排除所有内部推理。上下文压缩摘要使用公开消息与工具结果，压缩后从摘要继续。 [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/) · [运行记录与 Trace](observability.md)

`SK_LLM_DEFAULT_MODEL` 是发送给服务的模型名。自定义服务可通过 `SK_LLM_BASE_URL` 指定地址，凭证通过环境变量提供。OpenAI 兼容适配器允许环回地址上的服务省略外部凭证。端点和模型名共同形成知识授权里显示的模型接收端。更换接收端后，在知识库检查当前会话授权。配置读取发生在守护进程启动时。 [用户指南](../guide/README.md) · [环境变量示例](../../.env.example) · [接收端](../../src/shorekeeper/core/llm/factory.py#L85) · [记忆授权](memory.md#写入授权和撤回)

## 一次响应怎样进入下一步

```mermaid
sequenceDiagram
    participant Main as AgentLoop
    participant P as LLMProvider
    participant L as 模型服务
    participant Tool as 工具执行
    participant UI as CLI / TUI
    Main->>P: 消息、系统提示、已注册工具
    P->>L: 发出模型请求
    loop 收到文本增量
        L-->>P: 文本片段
        P-->>UI: EventBus 推送 llm.token
    end
    L-->>P: 完成原因和用量
    P-->>Main: LlmResponse
    alt 模型请求工具
        Main->>Tool: 带工具调用 ID 的请求
        Tool-->>Main: 工具结果
        Main->>P: 追加工具结果后开始下一步
    else 模型给出最终答复
        Main-->>UI: 完成事件与答复
    end
```

两种适配器在本次调用开始时发布 `llm.model_selected`，流式文本经 `llm.token` 到终端，用量经 `llm.usage` 发布。响应统一成 `LlmResponse`，包含文本、工具调用和结束原因。状态为 `tool_use` 时，`AgentLoop` 按调用 ID 关联工具结果，附加到下一次请求。状态为 `end_turn` 时，Agent 完成答复。有待核实的知识证据时，还会进入引用核对。 [Anthropic 流式调用](../../src/shorekeeper/core/llm/provider.py#L126) · [OpenAI 兼容流式调用](../../src/shorekeeper/core/llm/openai_provider.py#L258) · [AgentLoop](../../src/shorekeeper/core/loop.py#L70)

## 超时、重试和上下文用量

| 现象 | 如何继续 |
| --- | --- |
| 模型连接、超时、限速或服务端错误，且本次尚未推送文本 | 两种适配器对列入重试范围的异常最多尝试三次，前两次失败后分别等待 1 秒和 2 秒。 |
| 已推送文本后出现流式错误 | 异常交回循环，避免终端重复显示同一段内容。运行记录可用于核对失败在哪一步。 |
| 输出上限截断工具参数 | 适配器提供结束状态，循环将未完成的工具调用记录为失败结果，提示模型缩小下一步范围。 |
| 达到请求超时或整轮超时 | `llm.timeout_s` 控制模型客户端超时，默认 90 秒。`agent.run_timeout_s` 控制整轮循环，默认 0 表示不启用。 |
| 达到显式步数上限 | 主 Agent 的 `agent.max_steps` 默认为空。设置正整数后，最后一步用于整理已有结果并报告达到上限。一步预算允许一次普通模型调用。子 Agent 继续按角色或缺省值限制步数。 |

Anthropic 的输入上下文用量包含缓存读取和创建用量。OpenAI 兼容服务未返回用量时，适配器估算输入和输出 token。费用按模型价格表估算，当前循环没有依据累计费用强制中止的条件。带工具的长任务达到默认 `0.75` 上下文比例时，可触发自动压缩。 [模型重试](../../src/shorekeeper/core/llm/provider.py#L165) · [运行上限](../../src/shorekeeper/core/runner.py#L389) · [价格与估算](../../src/shorekeeper/core/compact/budget.py#L41) · [压缩条件](../../src/shorekeeper/core/loop.py#L212)

## 验证真实模型和工具往返

在 ShoreKeeperCode 仓库根目录执行下面的命令。需要已安装依赖、配置可用的模型，并且守护进程从此目录启动。已有从其他目录启动的守护进程时，可以在 TUI 中登记并选择本仓库，再发送同一任务。

```bash
uv run sk run "请用 read_file 读取 pyproject.toml，然后报告项目名称" --approval-mode read-only
```

预期终端显示 `read_file` 调用、项目名称和完成状态。把输出中的完整运行 ID 代入[运行事件与 Trace](observability.md#查一次运行的时间线)的命令，可以查看往返顺序、每步结束状态及用量。在同一目录配置真实 `ANTHROPIC_API_KEY` 后，下面的集成测试用临时文件验证完整工具回合，预期断言文件读取、用量事件与成功状态。

```bash
uv run pytest tests/integration/test_run_e2e.py::test_run_e2e_reads_file_and_succeeds -q
```

[真实模型用例](../../tests/integration/test_run_e2e.py#L36) · [协议转换测试](../../tests/unit/test_openai_provider.py#L65)
