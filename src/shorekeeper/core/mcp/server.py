from __future__ import annotations

import logging

from shorekeeper.core.config import McpServerConfig
from shorekeeper.core.mcp.client import McpClient
from shorekeeper.core.mcp.tool import McpTool
from shorekeeper.core.tools.registry import ToolRegistry

log = logging.getLogger(__name__)


# 管理所有 MCP server 连接的生命周期：启动、工具发现、注册、关闭
class McpServerManager:
    def __init__(self) -> None:
        self._clients: dict[str, McpClient] = {}
        self._tools: list[McpTool] = []
        self._server_info: list[tuple[str, bool, int, str]] = []

    # 依次连接每个 MCP server，发现工具后缓存供后续 registry 使用；失败时记录日志并跳过
    async def start_all(self, servers: list[McpServerConfig]) -> None:
        self._server_info.clear()
        for cfg in servers:
            try:
                client = await self._connect(cfg)
                try:
                    tool_defs = await client.list_tools()
                except Exception:
                    await client.close()
                    raise
                server_name = cfg.name
                tool_count = len(tool_defs)

                # 当 MCP 工具调用发生底层断连时同步刷新服务器健康状态
                def _mark_down(name: str = server_name, count: int = tool_count) -> None:
                    self._mark_disconnected(name, count)

                for tool_def in tool_defs:
                    self._tools.append(McpTool(
                        client,
                        cfg.name,
                        tool_def,
                        domain=cfg.domain,
                        requires_approval=tool_def.name in cfg.write_tools,
                        max_output_chars=cfg.max_output_chars,
                        allowed_origins=cfg.allowed_origins,
                        on_unavailable=_mark_down,
                    ))
                self._clients[cfg.name] = client
                self._server_info.append((cfg.name, True, len(tool_defs), ""))
                log.info(
                    "mcp: server '%s' connected, %d tool(s) discovered",
                    cfg.name, len(tool_defs),
                )
            except Exception as exc:
                self._server_info.append((cfg.name, False, 0, str(exc)))
                log.exception("mcp: server '%s' failed to start, skipping", cfg.name)

    # 在运行期发生连接故障时将对应 MCP server 状态更新为未连接
    def _mark_disconnected(self, name: str, tool_count: int) -> None:
        self._server_info = [
            (srv, False, count, "connection lost") if srv == name else (srv, ok, count, err)
            for srv, ok, count, err in self._server_info
        ]

    # 返回所有已配置 MCP server 的连接状态与工具数摘要
    def server_statuses(self) -> list[tuple[str, bool, int, str]]:
        return list(self._server_info)

    # 将所有已发现的 MCP 工具注册到指定 registry
    def register_tools(self, registry: ToolRegistry) -> None:
        for tool in self._tools:
            registry.register(tool)

    # 返回已发现的 MCP 工具列表（用于 runner 每次 run 时注入新 registry）
    def get_tools(self) -> list[McpTool]:
        return list(self._tools)

    # 关闭所有 MCP 连接并终止 stdio 子进程
    async def stop_all(self) -> None:
        for name, client in list(self._clients.items()):
            try:
                await client.close()
                log.info("mcp: server '%s' closed", name)
            except Exception:
                log.warning("mcp: error closing server '%s'", name)
        self._clients.clear()

    # 根据 transport 类型建立连接
    async def _connect(self, cfg: McpServerConfig) -> McpClient:
        client = McpClient()
        if cfg.transport == "stdio":
            if not cfg.command:
                raise ValueError(f"mcp server '{cfg.name}': stdio transport requires 'command'")
            await client.connect_stdio(cfg.command, cfg.args, cfg.env or None)
        elif cfg.transport == "tcp":
            await client.connect_tcp(cfg.host, cfg.port)
        else:
            raise ValueError(f"mcp server '{cfg.name}': unknown transport '{cfg.transport}'")
        return client
