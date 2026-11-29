# 定义一个只读子 Agent

假设要让主 Agent 把入口核查交给一个小角色。在临时项目根目录添加 `.shorekeeper/agents/entry-reader.toml`。角色配置为 TOML。

```toml
[agent]
description = "只读核查命令入口"
system_prompt = "读取目标项目的入口说明和配置，列出命令对应的文件。"
allowed_tools = ["read_file", "list_dir"]
disallowed_tools = ["write_file", "bash", "code_exec", "spawn_agent"]
max_steps = 4
```

在绑定该项目的新会话里输入「请用 entry-reader 子 Agent 核查 README.md 和 pyproject.toml 记录的命令入口，然后汇总」。如果模型实际调用 `spawn_agent`，事件会显示子运行开始及结束。工具记录中的读取范围应符合角色与父级的共同限制。查看结果时保留父、子运行 ID。

角色也可放在用户 `~/.shorekeeper/agents/`。默认开放的内置角色是 `planner`、`executor`、`reviewer`。示例省略 `model`，沿用父级配置。显式指定异构模型时还涉及提供商凭证和数据接收边界，只在确认接收端和角色工具后操作。 [角色加载器](../../src/shorekeeper/core/agents/loader.py) · [子 Agent 工具](../../src/shorekeeper/core/subagent/tool.py)

在源码仓库根运行 `uv run pytest tests/unit/test_multi_agent_upgrade.py -q`，核对动态发现、共享任务和独立编排接口。交互协作的边界见 [多 Agent](../architecture/multi-agent.md)。
