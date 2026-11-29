---
title: 架构与排障
description: 检查 sk-core 的状态与日志，根据运行标识定位 Trace 中的故障。
---

## 检查守护进程

`sk` 和 `sk-tui` 是终端入口，`sk-core` 管理会话、模型调用和工具执行，并向终端返回运行事件。开发环境可用下列命令检查默认地址 `127.0.0.1:7437` 上的守护进程。`core status` 检查 TCP 端口，`ping` 检查 JSON-RPC 请求和响应。 [运维手册](https://github.com/xushen666/ShoreKeeperCode/blob/main/RUNBOOK.md) · [协议文档](https://github.com/xushen666/ShoreKeeperCode/blob/main/WIRE_PROTOCOL.md)

```sh
uv run sk core status
uv run sk ping
```

需要手动管理进程时，运行 `uv run sk core start` 或 `uv run sk core stop`。若启动失败，查看 `~/.shorekeeper/logs/daemon-boot.log`。进程日志默认在 `~/.shorekeeper/logs/core.log`，可用 `SK_LOG_FORMAT=json` 启用结构化日志。

## 查询一次运行的 Trace

从 `sk run` 的 `[run]` 行取得完整运行标识，将命令里的 `RUN_ID` 替换为该标识。`--summary` 查看首个故障层、耗时、Token 与估算费用。`--layer llm` 查看模型请求和响应记录，`--raw` 输出 NDJSON。需要实时观察新记录时使用 `--follow`。

```sh
uv run sk trace RUN_ID --summary
uv run sk trace RUN_ID --layer llm
uv run sk trace --follow
```

Trace 默认保存在 `~/.shorekeeper/traces/daemon.jsonl`。可将 `[trace].include_llm_payload` 设置为 `false`，让模型 Trace 记录仅保留摘要。 [Trace 命令源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/cli/commands/trace.py)

## 按故障层排查

| `fault_layer` | 首先检查 |
| --- | --- |
| `prompt` | 打开该运行的上下文，确认触发了哪项输入防护。 |
| `retrieval` | 检查资料是否已导入、当前会话是否有读取授权，以及索引或向量后端的报错。 |
| `tool` | 核对工具参数、目录边界、审批决定与工具失败原因。 |
| `model` | 检查模型名、端点和凭证，再查看错误是否与请求超时或运行步数有关。 |
| `state` | 检查是否有同一会话中的任务正在运行，或写入操作使用了过期修订。 |

故障层来自 Trace 对事件与错误类型的归类，可结合日志中的具体错误定位问题。 [归类源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/trace/record.py) · [记忆与知识库](../knowledge/) · [模型与配置](../models/)

## 使用 Docker Compose

在仓库根目录按 `.env.example` 配置本机 `.env`。Compose 提供 `sk-core` 与 `sk-cli` 服务，适合启动守护进程并查看其日志。 [Compose 配置](https://github.com/xushen666/ShoreKeeperCode/blob/main/docker-compose.yml) · [运维手册](https://github.com/xushen666/ShoreKeeperCode/blob/main/RUNBOOK.md)

```sh
docker compose up -d sk-core
docker compose logs -f sk-core
```
