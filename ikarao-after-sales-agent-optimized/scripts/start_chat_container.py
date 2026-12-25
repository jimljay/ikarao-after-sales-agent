#!/usr/bin/env python3
"""Docker entrypoint for the isolated Online Chat API container.

Validates the complete container environment against the strict allowlist,
constructs a clean child environment without base-image build metadata
(such as GPG_KEY), and execs a single-worker uvicorn process.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.chat_config import (  # noqa: E402
    CHAT_ENV_ALLOWED_KEYS,
    CONTAINER_BUILD_METADATA_KEYS,
    FORBIDDEN_ENV_KEYS,
    FORBIDDEN_ENV_PREFIXES,
    OS_RUNTIME_ENV_ALLOWLIST,
    RUNTIME_ENV_ALLOWLIST,
    EnvironmentIsolationError,
)

# Exact standard runtime variables preserved for the child process.
_CHILD_RUNTIME_KEYS = OS_RUNTIME_ENV_ALLOWLIST | frozenset({"HOSTNAME", "PORT"})
_ALLOWED_INPUT_KEYS = (
    CHAT_ENV_ALLOWED_KEYS | RUNTIME_ENV_ALLOWLIST | CONTAINER_BUILD_METADATA_KEYS
)


def _validate_port(value: str | None) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        return "8090"
    if not text.isdigit() or not (1 <= int(text) <= 65535):
        raise EnvironmentIsolationError("容器 PORT 必须为 1-65535 的合法端口")
    return text


def build_container_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Validate the incoming container environment and return a clean env.

    Any forbidden prefix/key (cloud or business credentials) and any unknown
    variable causes startup to fail closed.  Known python:3.12-slim build
    metadata is accepted on input but explicitly removed from the child env.
    """
    source = os.environ if environ is None else environ
    for key in source:
        if key in FORBIDDEN_ENV_KEYS or any(
            key.startswith(prefix) for prefix in FORBIDDEN_ENV_PREFIXES
        ):
            raise EnvironmentIsolationError(
                f"chat-api 环境隔离校验失败：禁止继承敏感环境变量 {key}"
            )
    for key in source:
        if key not in _ALLOWED_INPUT_KEYS:
            raise EnvironmentIsolationError(
                f"chat-api 严格环境白名单校验失败：禁止未知环境变量 {key}"
            )
    clean: dict[str, str] = {}
    for key, value in source.items():
        if key in CHAT_ENV_ALLOWED_KEYS or key in _CHILD_RUNTIME_KEYS:
            clean[key] = str(value)
    _validate_port(clean.get("PORT"))
    clean["CHAT_STRICT_ENV_ALLOWLIST"] = "true"
    return clean


def build_command(env: Mapping[str, str]) -> list[str]:
    port = _validate_port(env.get("PORT"))
    return [
        "uvicorn",
        "app.chat_api:app",
        "--host",
        "0.0.0.0",
        "--port",
        port,
        "--workers",
        "1",
        "--no-proxy-headers",
        "--no-server-header",
    ]


def main() -> None:
    clean_env = build_container_env()
    command = build_command(clean_env)
    os.execvpe(command[0], command, clean_env)


if __name__ == "__main__":
    main()
