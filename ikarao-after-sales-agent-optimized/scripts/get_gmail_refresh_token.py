#!/usr/bin/env python3
"""
One-time interactive helper to obtain a Gmail OAuth2 Refresh Token for support@ikarao.com.

Security guarantee:
  Requests ONLY gmail.readonly, gmail.compose, and gmail.modify — NEVER gmail.send.

Usage:
  1. Download Desktop App OAuth client JSON from Google Cloud Console -> save as client_secret.json
  2. Run: python3 scripts/get_gmail_refresh_token.py client_secret.json
  3. Sign in with support@ikarao.com in the browser window and approve the 3 draft-only scopes.
  4. Copy GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET, and GMAIL_REFRESH_TOKEN into your .env / Secret Manager.
"""
from __future__ import annotations

import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore

DRAFT_ONLY_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.modify",
]


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/get_gmail_refresh_token.py <path-to-client_secret.json>")
        sys.exit(1)

    secret_file = Path(sys.argv[1])
    if not secret_file.exists():
        print(f"Error: file not found: {secret_file}")
        sys.exit(1)

    flow = InstalledAppFlow.from_client_secrets_file(str(secret_file), scopes=DRAFT_ONLY_SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

    print("\n=== Copy these values into .env or Google Cloud Secret Manager ===")
    print(f"GMAIL_CLIENT_ID={creds.client_id}")
    print(f"GMAIL_CLIENT_SECRET={creds.client_secret}")
    print(f"GMAIL_REFRESH_TOKEN={creds.refresh_token}")
    print("==================================================================\n")


if __name__ == "__main__":
    main()
