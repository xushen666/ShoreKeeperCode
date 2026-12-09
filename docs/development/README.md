# 开发与扩展

先在一个临时项目里给 Agent 增加一条只读 Skill，观察工具记录。需要把行为放进 Python，或者接一个仓库外的进程时，再选择工具和 MCP 的入口。每个示例都说明改哪个文件、启动在哪个目录，以及怎样判断它工作了。

| 任务 | 阅读入口 |
| --- | --- |
| 写一个工具，检查参数模型、注册和结果 | [内置工具](tools.md) |
| 为一条常用任务增加斜杠命令 | [Skills](skills.md) |
| 给子 Agent 一个角色和工具名单 | [子 Agent](subagents.md) |
| 让外部进程向工作台提供一个只读工具 | [MCP](mcp.md) |

## 在仓库中做一次检查

在仓库根目录准备 Python 3.12 或 3.13 和 `uv`。首次同步依赖后，可以按下面顺序复核代码、类型、协议契约和固定评测。

```bash
uv sync
uv run ruff check src tests scripts
uv run mypy src
uv run pytest tests/unit -q
uv run pytest tests/integration -m "not integration" -q
uv run python scripts/gen_protocol_doc.py --check
uv run python scripts/run_evals.py --mode deterministic --baseline docs/evals-baseline.json
```

预期相关检查退出码为零。带 `integration` 标记的用例可能需要实机资源，运行前查看用例自己的配置前提。固定评测覆盖定义好的案例，数据与环境分别见 [评测基线](../evals-baseline.json) 和 [S13.5 验收](../stages/s13.5.md#52-全量门禁验证结果)。修改协议模型后，按 [开发约定](../../AGENTS.md) 重新生成 [协议文档](../../WIRE_PROTOCOL.md)。

## GitHub 只读自动审查

常规 CI 负责代码检查、测试和固定评测。独立的 Agent Review 可以从默认分支手工触发。将仓库变量 `SK_ENABLE_PR_REVIEW` 设为 `true` 后，指向 `main` 的同仓库 PR 也会触发审查。工作流使用目标分支的代码启动 Agent，将两端提交的差异保存到单独的输入目录。Agent 只可读取分配给它的差异文件。

在仓库的 Actions Secrets 设置 `SK_LLM_API_KEY`，或设置模型协议对应的 `ANTHROPIC_API_KEY` 或 `OPENAI_API_KEY`。仓库变量 `SK_LLM_PROVIDER`、`SK_LLM_DEFAULT_MODEL` 和 `SK_LLM_BASE_URL` 可指定协议、模型和服务地址。未指定协议和模型时，有 OpenAI 密钥或仅有通用密钥时使用 OpenAI 兼容协议，其余有 Anthropic 密钥的情况使用 Anthropic。没有凭证时，运行日志会说明已跳过。

较大的 PR 按文件分组，常规分组最多 128 KiB，超过 128 KiB 的单个文件独立成组。每组只读取自己的差异，工作流按原顺序输出各组审查结果。单个文件的差异超过读取工具的 512 KiB 上限时，整次审查在调用模型前退出。GitHub 比较 API 可能因差异过大拒绝下载，下载失败会让工作流停止。每组最多运行 120 秒，整个工作流最多运行 15 分钟。
