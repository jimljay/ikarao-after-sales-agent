"""Pure workbench page renderer shared by the Agent and upgrade verification.

This module has no Gmail, mailbox, account or runtime configuration dependency.
"""
from __future__ import annotations

from pathlib import Path

STATIC = Path(__file__).resolve().parent / "static"


def render_workbench_html(
    online_chat_enabled: bool = False,
    nonce: str | None = None,
) -> str:
    html = (STATIC / "workbench.html").read_text(encoding="utf-8")
    html = html.replace(
        "/*__FEATURES__*/",
        (STATIC / "workbench_features.js").read_text(encoding="utf-8"),
    )
    chat_js = (
        (STATIC / "workbench_online_chat.js").read_text(encoding="utf-8")
        if online_chat_enabled
        else ""
    )
    html = html.replace("/*__ONLINE_CHAT__*/", chat_js)
    if nonce is not None:
        html = html.replace("__NONCE__", nonce)
    return html
