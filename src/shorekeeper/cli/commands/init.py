from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path

_PROVIDER_DEFAULTS: dict[str, tuple[str, str, str]] = {
    "anthropic": ("claude-sonnet-4-6", "", "ANTHROPIC_API_KEY"),
    "openai_compatible": ("gpt-4o-mini", "https://api.openai.com/v1", "OPENAI_API_KEY"),
}


# 渲染结构化的 config.toml 初始内容
def _render_config_toml(
    *,
    provider: str,
    model: str,
    base_url: str,
    max_cost_usd: float,
    session_max_cost_usd: float,
    run_timeout_s: float,
) -> str:
    base_line = f'base_url = "{base_url}"\n' if base_url else '# base_url = ""\n'
    return (
        '# ShoreKeeperCode configuration (managed by `sk init`)\n\n'
        '[core]\n'
        'host = "127.0.0.1"\n'
        'port = 7437\n\n'
        '[llm]\n'
        f'provider = "{provider}"\n'
        f'default_model = "{model}"\n'
        f"{base_line}"
        'timeout_s = 90.0\n\n'
        '[budget]\n'
        f'max_cost_usd = {max_cost_usd}\n'
        f'session_max_cost_usd = {session_max_cost_usd}\n'
        'max_total_tokens = 200000\n'
        f'run_timeout_s = {run_timeout_s}\n'
        'warn_ratio = 0.8\n\n'
        '[permission]\n'
        'timeout_s = 60.0\n'
        'bash_allow_patterns = []\n'
        'bash_deny_patterns = []\n\n'
        '[logging]\n'
        'level = "INFO"\n'
        'format = "json"\n'
    )


# 渲染对应服务商的 .env 密钥模板内容
def _render_env_file(*, provider: str, env_var: str, api_key: str, base_url: str) -> str:
    lines = [
        "# ShoreKeeperCode secrets (do not commit to version control)",
        f"SK_LLM_PROVIDER={provider}",
    ]
    if base_url:
        lines.append(f"SK_LLM_BASE_URL={base_url}")
    if api_key:
        lines.append(f"{env_var}={api_key}")
        lines.append(f"SK_LLM_API_KEY={api_key}")
    else:
        lines.append(f"# {env_var}=")
        lines.append("# SK_LLM_API_KEY=")
    return "\n".join(lines) + "\n"


# 将文件写入磁碟并尽可能限制私钥权限为仅当前用户可读（0o600）
def _write_secret_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


# 确保工作区 .gitignore 包含 .shorekeeper/.env（仅当处于项目目录且已有 .gitignore 时）
def _ensure_gitignore_entry(project_dir: Path) -> None:
    gitignore = project_dir / ".gitignore"
    if not gitignore.exists():
        return
    existing = gitignore.read_text(encoding="utf-8")
    if ".shorekeeper/.env" not in existing:
        sep = "" if existing.endswith("\n") or not existing else "\n"
        gitignore.write_text(existing + sep + ".shorekeeper/.env\n", encoding="utf-8")


# 在可交互终端读取带默认值的输入，非交互环境直接返回默认值
def _prompt_with_default(label: str, default: str) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        raw = input(f"{label}{suffix}: ").strip()
    except EOFError:
        return default
    return raw or default


# 执行 sk init 配置向导，生成全局 ~/.shorekeeper 或项目级 .shorekeeper 配置与密钥文件
def cmd_init(
    *,
    local: bool = False,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    max_cost_usd: float | None = None,
    non_interactive: bool = False,
) -> None:
    interactive = sys.stdin.isatty() and not non_interactive

    resolved_provider = provider
    if resolved_provider is None:
        if interactive:
            print("Select LLM provider:")
            print("  1) anthropic (Claude API / Anthropic-compatible)")
            print("  2) openai_compatible (OpenAI / DeepSeek / OpenRouter / Ollama)")
            choice = _prompt_with_default("Provider [1/2]", "1")
            resolved_provider = "openai_compatible" if choice == "2" else "anthropic"
        else:
            resolved_provider = "anthropic"

    default_model, default_base, env_var = _PROVIDER_DEFAULTS.get(
        resolved_provider, ("claude-sonnet-4-6", "", "ANTHROPIC_API_KEY")
    )

    resolved_model = model or (
        _prompt_with_default("Default model", default_model) if interactive else default_model
    )
    if base_url is not None:
        resolved_base = base_url.strip()
    elif interactive:
        resolved_base = _prompt_with_default(
            "Base URL (blank for official)", default_base
        ).strip()
    else:
        resolved_base = ""

    resolved_key = api_key or ""
    if not resolved_key and interactive:
        try:
            resolved_key = getpass.getpass(f"API Key ({env_var}, optional for local): ").strip()
        except EOFError:
            resolved_key = ""

    resolved_cost = (
        max_cost_usd
        if max_cost_usd is not None
        else (
            float(_prompt_with_default("Per-run max cost (USD)", "1.0"))
            if interactive else 1.0
        )
    )

    target_dir = (Path.cwd() / ".shorekeeper") if local else (Path.home() / ".shorekeeper")
    target_dir.mkdir(parents=True, exist_ok=True)
    config_path = target_dir / "config.toml"
    env_path = target_dir / ".env"

    config_path.write_text(
        _render_config_toml(
            provider=resolved_provider,
            model=resolved_model,
            base_url=resolved_base,
            max_cost_usd=resolved_cost,
            session_max_cost_usd=max(5.0, resolved_cost * 5.0),
            run_timeout_s=300.0,
        ),
        encoding="utf-8",
    )
    _write_secret_file(
        env_path,
        _render_env_file(
            provider=resolved_provider,
            env_var=env_var,
            api_key=resolved_key,
            base_url=resolved_base,
        ),
    )
    if local:
        _ensure_gitignore_entry(Path.cwd())

    print(f"Initialized ShoreKeeper configuration in {target_dir}")
    print(f"  config: {config_path}")
    print(f"  env:    {env_path}")
    print("Next steps:")
    print("  1. Set your API key in .env (if omitted above)")
    print("  2. Launch TUI: sk")
    print('  3. Run a headless task: sk run "inspect this repository"')
