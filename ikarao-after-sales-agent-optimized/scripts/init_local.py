#!/usr/bin/env python3
"""Create a local .env and replace the access-secret placeholder, never print it."""
from __future__ import annotations

import re
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def initialize(root: Path = ROOT) -> Path:
    env = root / ".env"
    if not env.exists():
        env.write_text((root / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
    text = env.read_text(encoding="utf-8")
    match = re.search(r"^CRON_SHARED_SECRET=(.*)$", text, re.MULTILINE)
    current = match.group(1).strip().strip("\"'") if match else ""
    if len(current) < 24 or current.lower().startswith(("change_me", "your_", "replace_")):
        replacement = "CRON_SHARED_SECRET=" + secrets.token_urlsafe(32)
        text = re.sub(r"^CRON_SHARED_SECRET=.*$", replacement, text, flags=re.MULTILINE) if match else text + "\n" + replacement + "\n"
        env.write_text(text, encoding="utf-8")
    env.chmod(0o600)
    return env


if __name__ == "__main__":
    path = initialize()
    print(f"本地配置已准备好：{path}")
    print("私有接口的 x-cron-secret 请使用此文件中的 CRON_SHARED_SECRET；不要分享此文件。")
