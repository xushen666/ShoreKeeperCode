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
