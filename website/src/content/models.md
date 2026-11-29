---
title: 模型与配置
description: 设置 Anthropic 或 OpenAI 兼容模型，了解全局与项目配置的覆盖顺序。
---

## 选择模型协议

配置向导支持 `anthropic` 和 `openai_compatible`。将 `[llm].provider` 设为 `auto` 时，项目根据模型名称和环境变量选择协议。接入第三方兼容服务时，可以显式设置协议和服务给出的基础地址。 [模型工厂](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/llm/factory.py)

| 连接方式 | `provider` | 可用的凭证变量 |
| --- | --- | --- |
| Anthropic 原生协议 | `anthropic` | `ANTHROPIC_API_KEY` 或 `SK_LLM_API_KEY` |
| OpenAI 兼容服务 | `openai_compatible` | `OPENAI_API_KEY` 或 `SK_LLM_API_KEY` |
| 本机的 OpenAI 兼容服务 | `openai_compatible` | 基础地址使用 `localhost`、`127.0.0.1` 或 `::1` 时可留空 |

## 初始化全局或项目配置

在 ShoreKeeperCode 仓库运行 `uv run sk init`，将用户级配置写入 `~/.shorekeeper/`。加上 `--local` 可写入当前目录的 `.shorekeeper/`。如果已全局安装，可以在任意项目目录直接运行 `sk init --local`。向导把模型设置写入 `config.toml`，凭证保存到 `.env`。请将含凭证的 `.env` 保留在本机。 [快速开始](../../quickstart/) · [配置向导源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/cli/commands/init.py)

例如，本机已运行 Ollama 并安装 `qwen2.5-coder:7b` 时，可以在 `config.toml` 中配置以下端点。

```toml
[llm]
provider = "openai_compatible"
default_model = "qwen2.5-coder:7b"
base_url = "http://127.0.0.1:11434/v1"
```

## 检查配置覆盖顺序

对同一个支持环境变量覆盖的设置，优先级从高到低依次为系统环境变量、项目根目录 `.env`、项目 `.shorekeeper/.env`、用户目录 `~/.shorekeeper/.env`、项目 `.shorekeeper/config.toml`、用户目录 `~/.shorekeeper/config.toml`、内置默认值。设置 `SK_CONFIG` 时，TOML 配置改从指定路径加载。 [配置加载源码](https://github.com/xushen666/ShoreKeeperCode/blob/main/src/shorekeeper/core/config.py) · [环境变量模板](https://github.com/xushen666/ShoreKeeperCode/blob/main/.env.example)

## 检查连通与超时

若 `uv run sk ping` 成功但首次请求失败，检查所选协议、基础地址、模型名和对应凭证是否匹配。`ping` 检查的是客户端与守护进程的连接。`[llm].timeout_s` 控制模型请求超时，默认 90 秒。`[agent].run_timeout_s` 控制整次运行的时间，默认 `0`，表示不限时。修改配置后可从目标目录重新启动守护进程。 [架构与排障](../operations/)
