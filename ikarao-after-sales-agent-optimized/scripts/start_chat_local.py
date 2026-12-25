#!/usr/bin/env python3
"""Launch the isolated Online Chat API on loopback with a strict clean env."""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
from typing import Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.chat_config import CHAT_ENV_ALLOWED_KEYS

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8091
DEFAULT_ENV_FILE = ".env.chat"
DEFAULT_DB_PATH = ".data-chat/online_chat.db"

# Chat-only configuration whitelist, derived from app.chat_config so it can
# never drift from the isolated Chat API allowlist.
CHAT_ENV_KEYS: tuple[str, ...] = tuple(sorted(CHAT_ENV_ALLOWED_KEYS))

RUNTIME_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "TZ",
    "PYTHONUNBUFFERED",
)

ALLOWED_ENV_KEYS = frozenset(CHAT_ENV_KEYS + RUNTIME_ENV_KEYS)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

LOCAL_DEFAULTS: dict[str, str] = {
    "ONLINE_CHAT_DB_PATH": DEFAULT_DB_PATH,
    "ONLINE_CHAT_ALLOW_INSECURE_LOCAL": "true",
    "CHAT_COOKIE_NAME": "__Host-ikarao_chat_session",
    "CHAT_COOKIE_SECURE": "false",
    "CHAT_REQUIRE_HTTPS": "false",
    "CHAT_TRUSTED_PROXY_IPS": "127.0.0.1",
    "CHAT_TRUSTED_INTERNAL_IPS": "127.0.0.1",
    "CHAT_ALLOWED_ORIGINS": (
        "http://127.0.0.1:8090,http://127.0.0.1:8091,http://127.0.0.1:8081,"
        "http://127.0.0.1:8082,http://localhost:8090,http://localhost:8091,"
        "http://localhost:8081,http://localhost:8082"
    ),
}


def read_env_file(path: Path | None) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def build_clean_env(
    source: Mapping[str, str] | None = None,
    *,
    env_file: Path | None = None,
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return only runtime essentials and whitelisted Chat configuration.

    Sensitive host variables (GMAIL_*, LLM_*, LINGXING_*, etc.) are never
    inherited, regardless of what the caller's shell or env file contains.
    """
    inherited = dict(source or {})
    clean: dict[str, str] = {}
    for key in RUNTIME_ENV_KEYS:
        if key in inherited:
            clean[key] = inherited[key]
    for key in CHAT_ENV_KEYS:
        if key in inherited:
            clean[key] = inherited[key]
    file_values = read_env_file(env_file)
    for key in CHAT_ENV_KEYS:
        if key in file_values:
            clean[key] = file_values[key]
    for key, value in LOCAL_DEFAULTS.items():
        clean.setdefault(key, value)
    for key, value in dict(overrides or {}).items():
        if key in ALLOWED_ENV_KEYS:
            clean[key] = str(value)
    clean.setdefault("PYTHONUNBUFFERED", "1")
    return clean


def validate_loopback_host(host: str) -> str:
    value = str(host or "").strip().lower()
    if value not in LOOPBACK_HOSTS:
        raise ValueError(
            f"本地 Chat API 仅允许监听回环地址（127.0.0.1/::1/localhost），拒绝：{host}"
        )
    return value


def build_command(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> list[str]:
    host = validate_loopback_host(host)
    return [
        sys.executable,
        "-m",
        "uvicorn",
        "app.chat_api:app",
        "--host",
        host,
        "--port",
        str(port),
        "--workers",
        "1",
        "--no-proxy-headers",
        "--no-server-header",
    ]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Start local Online Chat API")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--env-file", type=Path, default=Path(DEFAULT_ENV_FILE))
    parser.add_argument("--db", default=None, help="Override ONLINE_CHAT_DB_PATH")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        args.host = validate_loopback_host(args.host)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv: list[str] | None = None) -> int:
    import os

    args = parse_args(argv)
    overrides: dict[str, str] = {}
    if args.db:
        overrides["ONLINE_CHAT_DB_PATH"] = str(args.db)
    clean_env = build_clean_env(os.environ, env_file=args.env_file, overrides=overrides)
    db_path = Path(clean_env["ONLINE_CHAT_DB_PATH"])
    if not db_path.is_absolute():
        db_path = Path.cwd() / db_path
    command = build_command(host=args.host, port=args.port)
    if args.dry_run:
        print(" ".join(command))
        return 0
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    completed = subprocess.run(command, cwd=str(PROJECT_ROOT), env=clean_env, check=False)
    return int(completed.returncode or 0)


if __name__ == "__main__":
    raise SystemExit(main())
