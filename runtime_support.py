"""Small shared helpers for durable reports and credential-safe diagnostics."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_HOST_SECRET_ENVS: set[str] = set()
_SECRET_ENV = re.compile(r"(?:API_?KEY|TOKEN|PASSWORD|PASSWD|SECRET|PRIVATE_KEY|CREDENTIALS?|AUTHORIZATION)$", re.I)
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SECRET_FIELD = re.compile(r"(?:^|[_-])(?:authorization|password|passwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|token|credentials?)(?:$|[_-])", re.I)


def _secret_values() -> set[str]:
    """Read only names needed for redaction; never log or persist this inventory."""
    names = {name for name in os.environ if _SECRET_ENV.search(name)}
    names.update(_HOST_SECRET_ENVS)
    names.update({"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPCUA_USERNAME", "OPCUA_PASSWORD"})
    configured = [os.environ.get("AGENT_API_KEY_ENV", "")]
    config_module = sys.modules.get("config")
    if config_module is not None:
        configured.append(getattr(config_module, "AGENT_API_KEY_ENV", ""))
        agent_config = getattr(config_module, "agent_cfg", {})
        if isinstance(agent_config, dict):
            configured.append(agent_config.get("api_key_env", ""))
        opcua_config = getattr(config_module, "opcua_cfg", {})
        if isinstance(opcua_config, dict):
            configured.extend(opcua_config.get(key, "") for key in ("username_env", "password_env"))
    names.update(name for name in configured if isinstance(name, str) and _ENV_NAME.fullmatch(name))
    return {os.environ[name] for name in names if os.environ.get(name)}


def _redact_text(text: str, values: set[str]) -> str:
    variants = set(values)
    for value in values:
        # Exceptions/argument reprs sometimes contain escaped rather than raw values.
        variants.add(repr(value)[1:-1])
        variants.add(json.dumps(value, ensure_ascii=False)[1:-1])
        variants.add(json.dumps(value, ensure_ascii=True)[1:-1])
    for value in sorted(variants, key=len, reverse=True):
        if not value:
            continue
        if len(value) <= 3 and value.isascii() and value.isalnum():
            # Short credentials must be masked without destroying words or Token counts.
            text = re.sub(r"(?<!\w)" + re.escape(value) + r"(?!\w)", "***REDACTED***", text)
        else:
            text = text.replace(value, "***REDACTED***")
    return text


def redact_secrets(text: str) -> str:
    """Sanitize plain text; use redact_data before serializing structured reports."""
    return _redact_text(str(text), _secret_values())


def redact_data(value: Any) -> Any:
    """Return a sanitized copy; never replace text in an already serialized JSON blob."""
    values = _secret_values()

    def visit(item: Any) -> Any:
        if isinstance(item, Mapping):
            output = {}
            for key, nested in item.items():
                safe_key = _redact_text(key, values) if isinstance(key, str) else key
                # Environment-variable names and key paths are metadata, not credentials.
                metadata = isinstance(key, str) and key.lower().endswith(("_env", "_path"))
                sensitive = isinstance(key, str) and not metadata and _SECRET_FIELD.search(key) is not None
                output[safe_key] = "***REDACTED***" if sensitive else visit(nested)
            return output
        if isinstance(item, (list, tuple)):
            return [visit(nested) for nested in item]
        if isinstance(item, str):
            return _redact_text(item, values)
        return item

    return visit(value)


def ensure_utf8_stdio() -> None:
    """管道/重定向输出统一 UTF-8，被 IDE 捕获或写日志时中文不乱码；交互控制台保持默认编码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream.isatty():
                continue
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def atomic_write(path: Path, content: str) -> None:
    """A stopped process must leave either the old or the new complete report."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
