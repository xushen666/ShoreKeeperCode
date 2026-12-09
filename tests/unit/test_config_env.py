from __future__ import annotations

from pathlib import Path

import pytest

from shorekeeper.core.config import (
    McpConfig,
    McpServerConfig,
    RetrievalConfig,
    ShoreKeeperConfig,
    get_config,
)


def _write_env(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


# 功能：验证 .env 文件中的值被正确加载并覆盖内建默认值
# 设计：写 .env 到临时目录并 chdir 进去，清除同名系统环境变量排除干扰，确认 .env 加载路径有效
def test_dotenv_base_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    _write_env(env_file, "SK_PORT=9999\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SK_PORT", raising=False)

    cfg = get_config()

    assert cfg.port == 9999


# 功能：验证系统环境变量的优先级高于 .env 文件中的值
# 设计：.env 写 9999，系统环境变量写 8888，确认最终值为 8888，对应四级优先链的顶层约束
def test_system_env_overrides_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    _write_env(env_file, "SK_PORT=9999\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SK_PORT", "8888")

    cfg = get_config()

    assert cfg.port == 8888


# 功能：验证 .env 文件不存在时静默跳过，使用内建默认值（不抛异常）
# 设计：chdir 到空目录，清除系统环境变量，确认 get_config() 不因 .env 缺失而崩溃，默认端口为 7437
def test_missing_env_file_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SK_PORT", raising=False)

    cfg = get_config()

    assert cfg.port == 7437


# 功能：验证 .env 中设置的 SK_CONFIG 能正确影响 TOML 配置文件的加载路径
# 设计：.env 指向自定义 TOML 文件，TOML 中写入不同端口，确认 .env 在 TOML 加载前被读取（优先级链的正确顺序）
def test_dotenv_before_toml_sk_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toml_path = tmp_path / "custom.toml"
    toml_path.write_bytes(b'[core]\nport = 5555\n')

    env_file = tmp_path / ".env"
    _write_env(env_file, f"SK_CONFIG={toml_path}\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SK_CONFIG", raising=False)
    monkeypatch.delenv("SK_PORT", raising=False)

    cfg = get_config()

    assert cfg.port == 5555


# 功能：验证同一变量经过完整四级优先链后，最终值为最高优先级来源（系统环境变量）
# 设计：同时设置默认值(7437)/TOML(6000)/.env(7000)/系统环境变量(8000)，确认最终值为 8000，是优先级链的综合正确性验证
def test_priority_chain_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 默认值：7437
    # TOML：6000
    # .env：7000
    # 系统环境变量：8000（最高）
    toml_path = tmp_path / "shorekeeper.toml"
    toml_path.write_bytes(b'[core]\nport = 6000\n')

    env_file = tmp_path / ".env"
    _write_env(env_file, "SK_PORT=7000\n")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SK_CONFIG", str(toml_path))
    monkeypatch.setenv("SK_PORT", "8000")

    cfg = get_config()

    assert cfg.port == 8000


# 功能：验证主 Agent 的步数上限由用户显式设置
# 设计：加载临时 TOML 文件，覆盖缺省、旧配置及环境变量覆盖三种情况
@pytest.mark.parametrize(
    ("toml_content", "env_value", "expected"),
    [
        ("[agent]\n", None, None),
        ("[agent]\nmax_steps = 20\n", None, 20),
        ("[agent]\nmax_steps = 20\n", "3", 3),
    ],
)
def test_agent_max_steps_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    toml_content: str,
    env_value: str | None,
    expected: int | None,
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(toml_content, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("SK_CONFIG", str(config_path))
    monkeypatch.delenv("SK_MAX_STEPS", raising=False)
    if env_value is not None:
        monkeypatch.setenv("SK_MAX_STEPS", env_value)

    assert get_config().agent.max_steps == expected


# 功能：验证配置对象的字符串表示不会把密钥字段与 MCP 环境变量打印为明文
# 设计：构造包含 embedding/rerank API key 与 MCP env 的 ShoreKeeperConfig，断言 repr(cfg) 中不包含这些敏感值
def test_config_repr_hides_secrets() -> None:
    cfg = ShoreKeeperConfig(
        retrieval=RetrievalConfig(
            embedding_api_url="https://example.com/v1/embeddings",
            embedding_api_key="secret-embed-key-123",
            embedding_model="BAAI/bge-m3",
            rerank_api_url="https://example.com/v1/rerank",
            rerank_api_key="secret-rerank-key-456",
            rerank_model="BAAI/bge-reranker-v2-m3",
        ),
        mcp=McpConfig(
            servers=[
                McpServerConfig(
                    name="exa",
                    command="npx",
                    env={"EXA_API_KEY": "secret-exa-key-789"},
                )
            ]
        ),
    )

    rendered = repr(cfg)

    assert "secret-embed-key-123" not in rendered
    assert "secret-rerank-key-456" not in rendered
    assert "secret-exa-key-789" not in rendered
    assert "embedding_api_key" not in rendered
    assert "rerank_api_key" not in rendered
    assert cfg.retrieval.embedding_api_key == "secret-embed-key-123"
    assert cfg.retrieval.rerank_api_key == "secret-rerank-key-456"
    assert cfg.mcp.servers[0].env == {"EXA_API_KEY": "secret-exa-key-789"}


# 功能：验证三层 .env 优先级与新增 LLM/Budget 环境变量覆盖及 JSON 日志格式化
# 设计：构造全局 ~/.shorekeeper/.env 与局部 .env 检验覆盖顺序，验证 JSON Formatter 产出合法单行 JSON
def test_llm_budget_env_and_json_logging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import logging

    from shorekeeper.core.logging_setup import setup_logging

    fake_home = tmp_path / "home"
    global_env = fake_home / ".shorekeeper" / ".env"
    global_env.parent.mkdir(parents=True)
    _write_env(global_env, "SK_LLM_PROVIDER=anthropic\nSK_RUN_TIMEOUT_S=120\n")

    proj_env = tmp_path / ".shorekeeper" / ".env"
    proj_env.parent.mkdir(parents=True)
    _write_env(proj_env, "SK_LLM_PROVIDER=openai_compatible\nSK_LLM_DEFAULT_MODEL=gpt-4o-mini\n")

    _write_env(tmp_path / ".env", "SK_RUN_TIMEOUT_S=45.5\n")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    for key in (
        "SK_CONFIG", "SK_LLM_PROVIDER", "SK_LLM_DEFAULT_MODEL", "SK_RUN_TIMEOUT_S",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    cfg = get_config()
    assert cfg.llm.provider == "openai_compatible"
    assert cfg.llm.default_model == "gpt-4o-mini"
    assert cfg.agent.run_timeout_s == 45.5

    cfg.logging.file = ""
    cfg.logging.format = "json"
    buf = io.StringIO()
    monkeypatch.setattr("sys.stderr", buf)
    setup_logging(cfg)
    logging.getLogger("test.json").info('line1 "quoted"\nline2')
    parsed = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert parsed["source"] == "test.json"
    assert '"quoted"' in parsed["msg"]
    assert "\n" in parsed["msg"]
