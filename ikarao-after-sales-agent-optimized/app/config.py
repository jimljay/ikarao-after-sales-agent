from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_MODELS = {
    "deepseek": "deepseek-chat",
    "gemini": "gemini-2.5-pro",
    "openai": "gpt-4o-mini",
    "openai_compatible": "deepseek-chat",
}

DEFAULT_BASE_URLS = {
    "deepseek": "https://api.deepseek.com",
    "openai": "https://api.openai.com/v1",
    "openai_compatible": "https://api.deepseek.com",
    "gemini": "",
}


def _clean_secret(value: str) -> str:
    val = (value or "").strip()
    if val.startswith("your_") and val.endswith("_here"):
        return ""
    if val in (
        "your_deepseek_api_key",
        "your_gemini_api_key_here",
        "your_llm_api_key_here",
        "your_google_oauth_client_id",
        "your_google_oauth_client_secret",
        "your_gmail_refresh_token",
        "your_lingxing_app_id",
        "your_lingxing_app_secret",
        "your_lingxing_mcp_url",
        "your_lingxing_x_mcp_key",
    ):
        return ""
    return val


def _parse_bool(raw: str, default: bool) -> bool:
    v = (raw or "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return default


@dataclass(frozen=True)
class Settings:
    # Unified LLM Provider (deepseek | gemini | openai_compatible)
    llm_provider: str
    llm_api_key: str
    llm_model: str
    llm_base_url: str
    llm_supports_vision: bool

    # Gmail OAuth2 (Draft-only scopes; never gmail.send)
    support_email: str
    gmail_client_id: str
    gmail_client_secret: str
    gmail_refresh_token: str

    # Lingxing ERP — Remote MCP Server (Preferred when only MCP interface is available)
    lingxing_mcp_url: str
    lingxing_mcp_key: str
    lingxing_mcp_auth_header: str
    lingxing_mcp_readonly_guard: bool
    lingxing_mcp_tool_allowlist: Tuple[str, ...]

    # Lingxing ERP — Legacy OpenAPI Fallback
    lingxing_base_url: str
    lingxing_app_id: str
    lingxing_app_secret: str

    # Gmail Labels (configurable to reuse existing openclaw-* or new AI-* labels)
    label_draft_ready: str
    label_need_order_id: str
    label_escalation: str
    label_processed: str

    # Runtime
    cron_shared_secret: str
    state_backend: str
    sqlite_db_path: str
    min_attachment_bytes: int
    max_scan_threads: int

    # Paths
    rules_dir: Path
    skills_dir: Path
    operations_db_path: str = str(PROJECT_ROOT / ".data" / "operations.db")
    pubsub_audience: str = ""
    pubsub_service_account: str = ""
    pubsub_subscription: str = ""
    worker_enabled: bool = True
    job_max_attempts: int = 3
    llm_escalation_model: str = ""
    manual_generate_enabled: bool = True

    @property
    def label_map(self) -> dict[str, str]:
        return {
            "AI-Draft-Ready": self.label_draft_ready,
            "AI-Need-Order-ID": self.label_need_order_id,
            "AI-Escalation": self.label_escalation,
        }

    @property
    def lingxing_mode(self) -> str:
        if self.lingxing_mcp_url:
            return "mcp"
        if self.lingxing_app_id and self.lingxing_app_secret:
            return "openapi"
        return "none"

    @property
    def gemini_api_key(self) -> str:
        return self.llm_api_key if self.llm_provider == "gemini" else ""

    @property
    def gemini_model(self) -> str:
        return self.llm_model

    @classmethod
    def from_env(cls) -> "Settings":
        # Respect process/--env-file values; direct uvicorn and the IDE wrapper
        # can also read the project's local .env without exposing credentials.
        from dotenv import load_dotenv
        load_dotenv(PROJECT_ROOT / ".env", override=False)
        provider = os.getenv("LLM_PROVIDER", "").strip().lower()
        if not provider:
            if _clean_secret(os.getenv("DEEPSEEK_API_KEY", "")):
                provider = "deepseek"
            elif _clean_secret(os.getenv("GEMINI_API_KEY", "")):
                provider = "gemini"
            else:
                provider = "deepseek"

        api_key = _clean_secret(os.getenv("LLM_API_KEY", ""))
        if not api_key:
            if provider == "gemini":
                api_key = _clean_secret(os.getenv("GEMINI_API_KEY", ""))
            elif provider == "deepseek":
                api_key = _clean_secret(os.getenv("DEEPSEEK_API_KEY", ""))
            else:
                api_key = _clean_secret(os.getenv("OPENAI_API_KEY", "")) or _clean_secret(
                    os.getenv("DEEPSEEK_API_KEY", "")
                )

        model = os.getenv("LLM_MODEL", "").strip()
        if not model:
            if provider == "gemini":
                model = os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_MODELS["gemini"]
            else:
                model = DEFAULT_MODELS.get(provider, "deepseek-chat")

        escalation_model = os.getenv("LLM_ESCALATION_MODEL", "").strip()
        if escalation_model.lower() in {"none", "off", "false"}:
            escalation_model = ""
        elif not escalation_model and provider == "deepseek" and model == "deepseek-chat":
            escalation_model = "deepseek-reasoner"

        base_url = os.getenv("LLM_BASE_URL", "").strip() or DEFAULT_BASE_URLS.get(provider, "")
        supports_vision = _parse_bool(os.getenv("LLM_SUPPORTS_VISION", ""), default=(provider == "gemini"))

        allowlist_raw = os.getenv("LINGXING_MCP_TOOL_ALLOWLIST", "").strip()
        allowlist = tuple(t.strip() for t in allowlist_raw.split(",") if t.strip())

        return cls(
            llm_provider=provider,
            llm_api_key=api_key,
            llm_model=model,
            llm_base_url=base_url.rstrip("/"),
            llm_supports_vision=supports_vision,
            support_email=os.getenv("SUPPORT_EMAIL", "support@ikarao.com").strip().lower(),
            gmail_client_id=_clean_secret(os.getenv("GMAIL_CLIENT_ID", "")),
            gmail_client_secret=_clean_secret(os.getenv("GMAIL_CLIENT_SECRET", "")),
            gmail_refresh_token=_clean_secret(os.getenv("GMAIL_REFRESH_TOKEN", "")),
            lingxing_mcp_url=_clean_secret(os.getenv("LINGXING_MCP_URL", "")),
            lingxing_mcp_key=_clean_secret(os.getenv("LINGXING_MCP_KEY", "")),
            lingxing_mcp_auth_header=os.getenv("LINGXING_MCP_AUTH_HEADER", "X-Mcp-Key").strip() or "X-Mcp-Key",
            lingxing_mcp_readonly_guard=_parse_bool(os.getenv("LINGXING_MCP_READONLY_GUARD", "true"), default=True),
            lingxing_mcp_tool_allowlist=allowlist,
            lingxing_base_url=os.getenv("LINGXING_BASE_URL", "https://openapi.lingxing.com").rstrip("/"),
            lingxing_app_id=_clean_secret(os.getenv("LINGXING_APP_ID", "")),
            lingxing_app_secret=_clean_secret(os.getenv("LINGXING_APP_SECRET", "")),
            label_draft_ready=os.getenv("LABEL_DRAFT_READY", "AI-Draft-Ready").strip() or "AI-Draft-Ready",
            label_need_order_id=os.getenv("LABEL_NEED_ORDER_ID", "AI-Need-Order-ID").strip() or "AI-Need-Order-ID",
            label_escalation=os.getenv("LABEL_ESCALATION", "AI-Escalation").strip() or "AI-Escalation",
            label_processed=os.getenv("LABEL_PROCESSED", "AI-Processed").strip() or "AI-Processed",
            cron_shared_secret=_clean_secret(os.getenv("CRON_SHARED_SECRET", "")),
            state_backend=os.getenv("STATE_BACKEND", "sqlite").strip().lower(),
            sqlite_db_path=os.getenv("SQLITE_DB_PATH", "").strip() or str(PROJECT_ROOT / ".data" / "processed_messages.db"),
            min_attachment_bytes=int(os.getenv("MIN_ATTACHMENT_BYTES", "10240")),
            max_scan_threads=int(os.getenv("MAX_SCAN_THREADS", "15")),
            rules_dir=PROJECT_ROOT / "rules",
            skills_dir=PROJECT_ROOT / "skills",
            operations_db_path=os.getenv("OPERATIONS_DB_PATH", "").strip() or str(PROJECT_ROOT / ".data" / "operations.db"),
            pubsub_audience=os.getenv("PUBSUB_AUDIENCE", "").strip(),
            pubsub_service_account=os.getenv("PUBSUB_SERVICE_ACCOUNT", "").strip().lower(),
            pubsub_subscription=os.getenv("PUBSUB_SUBSCRIPTION", "").strip(),
            worker_enabled=_parse_bool(os.getenv("WORKER_ENABLED", "true"), True),
            job_max_attempts=max(1, min(5, int(os.getenv("JOB_MAX_ATTEMPTS", "3")))),
            llm_escalation_model=escalation_model,
            manual_generate_enabled=_parse_bool(os.getenv("MANUAL_GENERATE_ENABLED", "true"), False),
        )
