"""Static guardrail scan for all Online Chat service and client files."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent

PYTHON_FILES = sorted(
    [
        *PROJECT_ROOT.glob("app/chat_*.py"),
        PROJECT_ROOT / "app" / "workbench_forward_auth.py",
        PROJECT_ROOT / "app" / "workbench_online_chat_routes.py",
    ]
)
JS_FILES = [
    PROJECT_ROOT / "app" / "static" / "chat-widget.js",
    PROJECT_ROOT / "app" / "static" / "workbench_online_chat.js",
]

FORBIDDEN_IMPORT_PREFIXES = (
    "app.gmail_client",
    "app.llm_providers",
    "app.lingxing_client",
    "app.lingxing_mcp_service",
    "app.social_inbox",
    "app.mailboxes",
    "app.mail_sync",
    "app.mail_archive",
    "app.mail_ad_",
    "app.operations",
    "app.review_routes",
    "app.config",
    "app.main",
    "app.storage_budget",
    "app.agent_runner",
    "app.followup_scanner",
    "app.gmail_scheduler",
    "app.review_mail",
    "boto3",
    "botocore",
    "openai",
    "litellm",
    "google.generativeai",
    "googleapiclient",
    "google.oauth2",
    "smtplib",
    "imaplib",
)

DANGEROUS_PYTHON_PATTERNS = (
    r"gmail\.send",
    r"drafts\s*\(\s*\)\s*\.\s*send",
    r"drafts\.send",
    r"messages\s*\(\s*\)\s*\.\s*send",
    r"\.send\s*\(",
    r"smtplib",
    r"sendmail",
    r"lingxing_client",
    r"lingxing_mcp_service",
    r"app\.llm_providers",
    r"app\.gmail_client",
    r"boto3",
    r"botocore",
    r"google\.generativeai",
    r"openai\.",
    r"BackgroundTasks",
    r"gmail_scheduler",
    r"followup_scanner",
)

DANGEROUS_JS_PATTERNS = (
    r"gmail",
    r"smtp",
    r"sendmail",
    r"lingxing",
    r"openai",
    r"gemini",
    r"deepseek",
    r"boto3",
    r"drafts\.send",
    r"messages\.send",
    r"sendEmail",
)


class TestOnlineChatGuardrails(unittest.TestCase):
    def test_python_chat_surface_has_no_gmail_llm_erp_r2_or_scheduling_imports(self):
        self.assertGreaterEqual(len(PYTHON_FILES), 14)
        for path in PYTHON_FILES:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                modules = []
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    modules = [node.module]
                for module in modules:
                    for forbidden in FORBIDDEN_IMPORT_PREFIXES:
                        if module == forbidden or module.startswith(forbidden + "."):
                            self.fail(
                                f"{path.relative_to(PROJECT_ROOT)} imports forbidden module {module}"
                            )

    def test_python_chat_surface_has_no_send_or_auto_email_logic(self):
        for path in PYTHON_FILES:
            source = path.read_text(encoding="utf-8")
            # chat_config intentionally names forbidden env prefixes (GMAIL_,
            # LLM_, etc.) to reject them; all other files are scanned verbatim.
            for pattern in DANGEROUS_PYTHON_PATTERNS:
                match = re.search(pattern, source, re.IGNORECASE)
                self.assertIsNone(
                    match,
                    f"{path.relative_to(PROJECT_ROOT)} matched dangerous pattern {pattern!r}",
                )
        config_source = (
            PROJECT_ROOT / "app" / "chat_config.py"
        ).read_text(encoding="utf-8")
        # Config isolation lists the sensitive prefixes; it must never read or
        # call any of them and must stay free of send/ERP/LLM client names.
        for forbidden in ("gmail.send", "drafts.send", "lingxing_client", "boto3", "smtplib"):
            self.assertNotIn(forbidden, config_source.lower())

    def test_frontend_widget_and_workbench_module_have_no_email_or_erp_clients(self):
        for path in JS_FILES:
            source = path.read_text(encoding="utf-8")
            for pattern in DANGEROUS_JS_PATTERNS:
                match = re.search(pattern, source, re.IGNORECASE)
                self.assertIsNone(
                    match,
                    f"{path.relative_to(PROJECT_ROOT)} matched forbidden pattern {pattern!r}",
                )
            # The only mail action is a visible mailto fallback link.
            if "mailto:" in source:
                self.assertIn("support@ikarao.com", source)


if __name__ == "__main__":
    unittest.main()
