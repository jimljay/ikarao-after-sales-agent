"""Phase 2B Shopify draft theme package and packaging allowlist tests."""
from __future__ import annotations

import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from app.chat_config import CHAT_ENV_ALLOWED_KEYS

PROJECT_ROOT = Path(__file__).resolve().parent.parent
THEME_ROOT = PROJECT_ROOT / "deploy" / "shopify-draft-theme"
SNIPPET = THEME_ROOT / "snippets" / "ikarao-online-chat.liquid"
SETTINGS = THEME_ROOT / "config" / "settings_schema_chat_fragment.json"
README = THEME_ROOT / "README.md"


class TestShopifyDraftTheme(unittest.TestCase):
    def setUp(self):
        self.snippet = SNIPPET.read_text(encoding="utf-8")
        self.settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
        self.readme = README.read_text(encoding="utf-8")

    def test_snippet_is_hard_disabled_with_zero_output_and_no_secrets(self):
        self.assertTrue(
            self.snippet.startswith("{% if settings.ikarao_chat_enabled %}")
        )
        self.assertTrue(self.snippet.endswith("{% endif %}"))
        inner = self.snippet[
            len("{% if settings.ikarao_chat_enabled %}") : -len("{% endif %}")
        ]
        self.assertIn("<script", inner)
        self.assertIn("defer", inner)
        self.assertIn("/widget/ikarao-chat.js", inner)
        self.assertIn("data-chat-base=", inner)
        self.assertIn("data-site=", inner)
        self.assertIn("shop.permanent_domain | escape", inner)
        self.assertIn(
            "{% if customer and settings.ikarao_chat_token_endpoint != blank %}",
            inner,
        )
        self.assertIn("data-shopify-token-endpoint=", inner)
        self.assertIn(
            "settings.ikarao_chat_token_endpoint | escape", inner
        )
        # All Liquid output expressions in attributes must be escaped.
        for expression in re.findall(r"\{\{(.*?)\}\}", self.snippet):
            self.assertIn("escape", expression)
        lowered = self.snippet.lower()
        for forbidden in (
            "secret",
            "hmac",
            "password",
            "api_key",
            "admin_token",
            "verification_token",
            "shpat_",
            "shpss_",
            "chat_identity_hmac",
            "chat_shopify_assertion",
            "chat_service_secret",
            "innerhtml",
            "eval(",
            "document.write",
        ):
            self.assertNotIn(forbidden, lowered)
        # Nothing except the conditional wrapper exists outside the if-block.
        self.assertEqual(self.snippet, self.snippet.strip())

    def test_settings_schema_fragment_valid_json_and_defaults_fail_closed(self):
        settings = self.settings["settings"] if isinstance(self.settings, dict) else self.settings
        by_id = {item["id"]: item for item in settings}
        self.assertIs(by_id["ikarao_chat_enabled"]["default"], False)
        self.assertEqual(
            by_id["ikarao_chat_base_url"]["default"], "https://chat.ikarao.com"
        )
        self.assertEqual(by_id["ikarao_chat_token_endpoint"]["default"], "")
        self.assertNotIn("secret", json.dumps(self.settings).lower())

    def test_readme_documents_draft_import_csp_e2e_and_rollback(self):
        for expected in (
            "Draft",
            "Preview",
            "严禁直接修改",
            "CSP",
            "script-src",
            "connect-src",
            "img-src",
            "media-src",
            "https://chat.ikarao.com",
            "r2.cloudflarestorage.com",
            "data-shopify-token-endpoint",
            "ikarao_chat_enabled",
            "回滚",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.readme)
        self.assertIn("`false`", self.readme)
        self.assertNotIn("gmail.send", self.readme.lower())

    def test_packaging_scripts_include_theme_package_and_exclude_private_data(self):
        from scripts import package_github_update, package_release

        theme_files = [SNIPPET, SETTINGS, README]
        for module in (package_release, package_github_update):
            for path in theme_files:
                with self.subTest(module=module.__name__, path=str(path)):
                    self.assertTrue(module.included(path))
            blocked = [
                PROJECT_ROOT / ".data-chat" / "state.json",
                PROJECT_ROOT / "deploy" / "chat.env",
                PROJECT_ROOT / ".env",
            ]
            with patch.object(Path, "is_file", return_value=True), patch.object(
                Path, "is_symlink", return_value=False
            ):
                for path in blocked:
                    with self.subTest(
                        module=module.__name__, blocked=str(path)
                    ):
                        self.assertFalse(module.included(path))
            source = Path(module.__file__).read_text(encoding="utf-8")
            self.assertIn(".liquid", source)
            self.assertIn(".data-chat", source)
            self.assertIn(".env", source)

    def test_identity_config_keys_remain_whitelisted_without_forbidden_email_prefixes(self):
        required = {
            "CHAT_IDENTITY_VERIFICATION_ENABLED",
            "CHAT_IDENTITY_HMAC_SECRET",
            "CHAT_SHOPIFY_ASSERTION_SECRET",
            "CHAT_SHOPIFY_ALLOWED_SHOPS",
            "CHAT_EMAIL_CHALLENGE_TTL_SEC",
            "CHAT_EMAIL_CHALLENGE_WEBHOOK_URL",
            "CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET",
        }
        self.assertTrue(required.issubset(CHAT_ENV_ALLOWED_KEYS))
        from app.chat_config import FORBIDDEN_ENV_PREFIXES

        for prefix in ("GMAIL_", "SMTP_", "SENDGRID_", "SHOPIFY_ADMIN_"):
            self.assertIn(prefix, FORBIDDEN_ENV_PREFIXES)


if __name__ == "__main__":
    unittest.main()
