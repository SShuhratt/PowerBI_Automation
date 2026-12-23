#!/usr/bin/env python3
"""
humo_userbot.py - Strictly Read-Only @HUMOcardbot Listener for AutoBI Studio P2P Payments

SECURITY DESIGN:
- Strictly READ-ONLY: never sends, replies to, edits, or deletes any Telegram message.
- Listens ONLY to incoming messages from @HUMOcardbot (HUMOBOT_USERNAME env var).
- Filters strictly for incoming credits (`To'ldirish` / `➕`) via p2p_payments.parse_humobot_message().
- Signs every webhook payload with HMAC-SHA256 (X-P2P-Signature) using P2P_WEBHOOK_SECRET.

SETUP:
  1. pip install -r requirements-userbot.txt
  2. Get TG_API_ID and TG_API_HASH from https://my.telegram.org
  3. Run:  python humo_userbot.py --gen-session
     Copy the printed TG_STRING_SESSION into your VPS environment (never commit it!).
  4. Set env vars:
       TG_API_ID=...
       TG_API_HASH=...
       TG_STRING_SESSION=...
       P2P_WEBHOOK_SECRET=...          (must match Coolify app P2P_WEBHOOK_SECRET)
       AUTOBI_WEBHOOK_URL=https://autobi.uz/api/payments/p2p/humo-webhook
       HUMOBOT_USERNAME=HUMOcardbot    (optional)
  5. Run:  python humo_userbot.py
"""

import os
import sys
import json
import hmac
import time
import hashlib
import argparse
import asyncio
import urllib.request
import urllib.error

from p2p_payments import parse_humobot_message


def _sign_and_post(webhook_url: str, secret: str, raw_text: str, msg_id: int, retries: int = 3) -> bool:
    payload = json.dumps({
        "text": raw_text,
        "telegram_message_id": int(msg_id or 0),
        "source": "userbot",
    }).encode("utf-8")
    ts = str(int(time.time()))
    signed_data = f"{ts}.".encode("utf-8") + payload
    sig = hmac.new(secret.encode("utf-8"), signed_data, hashlib.sha256).hexdigest()

    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-P2P-Timestamp": ts,
                "X-P2P-Signature": f"sha256={sig}",
                "User-Agent": "AutoBI-HumoUserbot/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read().decode("utf-8", "replace")
                print(f"[+] Forwarded msg #{msg_id} -> HTTP {resp.status}: {body[:160]}")
                return True
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", "replace")
            print(f"[!] Attempt {attempt}/{retries} HTTP {exc.code}: {err_body[:160]}")
            if exc.code in (400, 401, 403):
                return False
        except Exception as exc:
            print(f"[!] Attempt {attempt}/{retries} network error: {exc}")
        if attempt < retries:
            time.sleep(2 ** attempt)
    return False


async def generate_session():
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = int(os.environ.get("TG_API_ID") or input("Enter TG_API_ID: ").strip())
    api_hash = (os.environ.get("TG_API_HASH") or input("Enter TG_API_HASH: ").strip())

    async with TelegramClient(StringSession(), api_id, api_hash) as client:
        sess_str = client.session.save()
        print("\n=== COPY INTO VPS ENV AS TG_STRING_SESSION (DO NOT COMMIT!) ===")
        print(sess_str)
        print("===============================================================\n")


async def run_listener():
    from telethon import TelegramClient, events
    from telethon.sessions import StringSession

    api_id = int(os.environ.get("TG_API_ID", "0") or 0)
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    session_str = os.environ.get("TG_STRING_SESSION", "").strip()
    webhook_secret = os.environ.get("P2P_WEBHOOK_SECRET", "").strip()
    webhook_url = os.environ.get("AUTOBI_WEBHOOK_URL", "https://autobi.uz/api/payments/p2p/humo-webhook").strip()
    humobot_username = os.environ.get("HUMOBOT_USERNAME", "HUMOcardbot").lstrip("@").strip()

    missing = [
        name for name, val in [
            ("TG_API_ID", api_id),
            ("TG_API_HASH", api_hash),
            ("TG_STRING_SESSION", session_str),
            ("P2P_WEBHOOK_SECRET", webhook_secret),
        ] if not val
    ]
    if missing:
        print(f"[!] Missing required environment variables: {', '.join(missing)}")
        sys.exit(1)

    client = TelegramClient(StringSession(session_str), api_id, api_hash)

    @client.on(events.NewMessage(chats=[humobot_username], incoming=True))
    async def on_humo_message(event):
        raw_text = (event.raw_text or "").strip()
        parsed = parse_humobot_message(raw_text)
        if not parsed:
            print(f"[-] Ignored non-credit message #{event.id} from @{humobot_username}")
            return
        print(
            f"[*] Incoming credit detected: {parsed['amount_uzs']:,.2f} UZS "
            f"(card *{parsed['card_last4'] or '????'}, src='{parsed['source_app']}')"
        )
        await asyncio.to_thread(_sign_and_post, webhook_url, webhook_secret, raw_text, event.id)

    await client.start()
    print(f"[*] Read-only @HUMOcardbot listener active for @{humobot_username} -> {webhook_url}")
    await client.run_until_disconnected()


def main():
    parser = argparse.ArgumentParser(description="AutoBI strictly read-only @HUMOcardbot listener")
    parser.add_argument("--gen-session", action="store_true", help="Interactively generate TG_STRING_SESSION")
    args = parser.parse_args()
    if args.gen_session:
        asyncio.run(generate_session())
    else:
        asyncio.run(run_listener())


if __name__ == "__main__":
    main()
