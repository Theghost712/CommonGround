"""Copy local OAuth credentials into backend/.env without displaying secrets.

Run after .secrets/gmail-oauth-client.json and .secrets/gmail-token.json exist.
"""
import json
import os
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
SECRETS = BACKEND / ".secrets"
CLIENT_FILE = SECRETS / "gmail-oauth-client.json"
TOKEN_FILE = SECRETS / "gmail-token.json"
ENV_FILE = BACKEND / ".env"


def read_client(data):
    return data.get("installed") or data.get("web") or data


def main():
    if not CLIENT_FILE.is_file() or not TOKEN_FILE.is_file():
        raise SystemExit("OAuth files are missing from backend/.secrets/.")

    client = read_client(json.loads(CLIENT_FILE.read_text(encoding="utf-8")))
    token = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    values = {
        "GMAIL_CLIENT_ID": client.get("client_id", ""),
        "GMAIL_CLIENT_SECRET": client.get("client_secret", ""),
        "GMAIL_REFRESH_TOKEN": token.get("refresh_token", ""),
    }
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise SystemExit("Missing OAuth fields: " + ", ".join(missing))

    sender = input("Gmail address authorized to send CommonGround emails: ").strip()
    if not sender or "@" not in sender:
        raise SystemExit("Enter a valid Gmail address.")
    values["GMAIL_SENDER_EMAIL"] = sender
    values["DEFAULT_FROM_EMAIL"] = f"CommonGround <{sender}>"
    values["EMAIL_BACKEND"] = "apps.common.email_backends.GmailAPIEmailBackend"

    existing = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    updated = []
    seen = set()
    for line in existing:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in values:
            if key not in seen:
                updated.append(f"{key}={values[key]}")
                seen.add(key)
        else:
            updated.append(line)
    for key, value in values.items():
        if key not in seen:
            updated.append(f"{key}={value}")

    ENV_FILE.write_text("\n".join(updated).rstrip() + "\n", encoding="utf-8")
    os.chmod(ENV_FILE, 0o600)
    print("Gmail API settings saved to backend/.env (values hidden).")
    print("Keep .env and backend/.secrets/ out of GitHub.")


if __name__ == "__main__":
    main()
