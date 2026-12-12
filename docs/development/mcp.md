# 接入一个只读 MCP 工具

先用工作台连接一个只返回固定短句的本地进程。这样可以独立观察工具发现、工具参数和结果回传。示例使用 [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) 的 `FastMCP`，需要 `uv` 能安装 SDK。

## 让服务器通过标准输入输出运行

在临时项目目录创建 `mcp_label.py`，使用同一目录启动守护进程。

```python
from mcp.server.fastmcp import FastMCP

server = FastMCP("labels")


# 向客户端返回一个不依赖本地资料的合成标签。
@server.tool()
def sample_label() -> str:
    return "琥珀灯塔"


if __name__ == "__main__":
    server.run(transport="stdio")
```

把以下配置追加到临时项目的 `.shorekeeper/config.toml`。该进程的标准输出用于协议消息。服务器诊断日志应写标准错误。

```toml
[[mcp.servers]]
name = "labels"
transport = "stdio"
command = "uv"
args = ["run", "--no-project", "--with", "mcp>=1,<2", "python", "mcp_label.py"]
```

从此目录启动或重启对应守护进程。模型配置可用时，在工作台用新的项目会话要求调用 `labels__sample_label`。预期已启动的服务报告一个工具，实际工具调用返回「琥珀灯塔」。可以在事件或 Trace 中区分服务连接失败、工具未发现和模型没有调用这三种情况。

## 连接和审批从哪里判断

`McpServerManager` 启动服务、发现工具，并用 `服务器名__工具名` 注册。stdio 使用 `command` 与 `args`。连接提供兼容消息传输的 TCP 服务时，使用 `transport = "tcp"`、`host` 和 `port`。对会写入外部系统的服务器，在 `write_tools` 列出服务端原始工具名，工具调用会经过强制审批。配置后重新查看模型和外部服务接收到的数据。 [服务管理](../../src/shorekeeper/core/mcp/server.py) · [扩展链路](../architecture/extensibility.md)

在源码仓库根运行 `uv run pytest tests/unit/test_mcp_tool.py -q`，复核命名、参数模式和错误映射。外部进程是否成功连接以本例或实际服务的工具发现记录为准。权限原因可沿 [工具与权限](../architecture/tools-and-permissions.md) 检查。
