#!/usr/bin/env python3
"""
Helper script invoked by imapsync (--oauthrefreshcmd1 or --oauthrefreshcmd2)
to retrieve or refresh an OAuth2 access token for a Google Workspace user
using the server's Domain-Wide Delegation Service Account credentials.
"""

import os
import sys

# Ensure project root is in sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

try:
    from google.oauth2 import service_account
    from google.auth.transport.requests import Request
    from core.config import load_config
except ImportError:
    # Auto-fallback to local .venv python if running under system python
    venv_python = os.path.join(PROJECT_DIR, ".venv", "bin", "python")
    if os.path.isfile(venv_python) and sys.executable != venv_python:
        os.execv(venv_python, [venv_python] + sys.argv)
    sys.exit(1)


def main():
    if len(sys.argv) < 2:
        sys.exit(1)

    target_email = sys.argv[1].strip().lower()
    token_file = sys.argv[2].strip() if len(sys.argv) > 2 else None

    if not target_email or "@" not in target_email:
        sys.exit(1)

    try:
        cfg = load_config()
        sa_path = cfg.dest_service_account_path or cfg.source_service_account_path
        if not sa_path or not os.path.exists(sa_path):
            common_paths = [
                os.path.join(PROJECT_DIR, "credentials", "service_account.json"),
                os.path.join(PROJECT_DIR, "credentials", "dest_service_account.json"),
                os.path.join(PROJECT_DIR, "credentials", "source_service_account.json"),
            ]
            for p in common_paths:
                if os.path.exists(p):
                    sa_path = p
                    break

        if not sa_path or not os.path.exists(sa_path):
            sys.exit(1)

        creds = service_account.Credentials.from_service_account_file(
            sa_path,
            scopes=["https://mail.google.com/"],
            subject=target_email,
        )
        creds.refresh(Request())
        if creds.token:
            token_str = creds.token.strip()
            if token_file:
                try:
                    with open(token_file, "w", encoding="utf-8") as f:
                        f.write(token_str + "\n")
                except Exception:
                    pass
            # imapsync also reads the access token from stdout
            print(token_str)
            sys.exit(0)
        else:
            sys.exit(1)
    except Exception:
        sys.exit(1)


if __name__ == "__main__":
    main()
