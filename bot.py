#!/usr/bin/env python3
"""
Telegram command handler (polling, no server). Run by .github/workflows/telegram_commands.yml.

Commands (only accepted from TELEGRAM_CHAT_ID; everyone else is silently ignored):
  /add <url>   /remove <url|number|pid>   /list   /check [url]   /digest   /monitor   /help
  Pasting a bare Flipkart URL also adds it.
"""
from __future__ import annotations

import json
import os
import re
import sys

import requests

import manage as m
import tracker as t

MAX_COMMANDS_PER_RUN = 10

HELP = (
    "🤖 <b>Flipkart price tracker</b>\n\n"
    "/add &lt;url&gt; – start tracking a product\n"
    "/remove &lt;url|number&gt; – stop tracking (numbers come from /list)\n"
    "/list – show tracked products\n"
    "/check – price summary of everything\n"
    "/check &lt;url&gt; – check one product (not saved unless already tracked)\n"
    "/digest – send the daily report now\n"
    "/monitor – run the price-drop check now\n\n"
    "Tip: paste a Flipkart link on its own to add it.\n"
    "Replies can take a few minutes – commands are picked up every ~5 min."
)


def get_updates(offset: int | None = None) -> list[dict]:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    params = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    if offset is not None:
        params["offset"] = offset
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", params=params, timeout=20)
    except requests.RequestException as e:
        raise RuntimeError(f"Telegram getUpdates failed: {type(e).__name__}") from None
    if not r.ok:
        raise RuntimeError(f"Telegram getUpdates error {r.status_code}: {r.text[:200]}")
    return r.json().get("result", [])


def handle(text: str) -> None:
    text = text.strip()
    if not text:
        return
    url = re.search(r"https?://\S+", text)
    if url and not text.startswith("/"):
        cmd, arg = "/add", url.group()
    elif text.startswith("/"):
        parts = text.split(None, 1)
        cmd, arg = parts[0].split("@")[0].lower(), (parts[1].strip() if len(parts) > 1 else "")
    else:
        t.send_telegram("🤔 I only understand commands. Send /help to see them.")
        return

    if cmd in ("/start", "/help"):
        t.send_telegram(HELP)
    elif cmd == "/list":
        m.do_list()
    elif cmd == "/add":
        if not arg:
            t.send_telegram("Usage: /add &lt;flipkart url&gt;")
            return
        t.send_telegram("⏳ Adding…")
        m.do_add(arg)
    elif cmd in ("/remove", "/delete"):
        if not arg:
            t.send_telegram("Usage: /remove &lt;url | number | pid&gt;  (see /list)")
            return
        m.do_remove(arg)
    elif cmd == "/check":
        t.send_telegram("⏳ Checking prices…")
        t.cmd_report(t.load_data(), "🔎 <b>Price check</b>", arg or None)
    elif cmd == "/digest":
        t.send_telegram("⏳ Building digest…")
        t.cmd_report(t.load_data(), "📊 <b>Price digest</b>")
    elif cmd == "/monitor":
        t.send_telegram("⏳ Running drop check…")
        t.cmd_monitor(t.load_data())
        t.send_telegram("✅ Drop check finished (alerts, if any, were sent above).")
    else:
        t.send_telegram("🤔 Unknown command. Send /help.")


def main() -> int:
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    updates = get_updates()
    if not updates:
        print("No new messages.")
        return 0
    # Confirm (consume) everything first so a crash can never re-run e.g. a /remove.
    get_updates(offset=max(u["update_id"] for u in updates) + 1)

    handled = 0
    for u in updates:
        msg = u.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != chat_id:
            print("Ignored message from another chat.")
            continue
        if handled >= MAX_COMMANDS_PER_RUN:
            t.send_telegram("⚠️ Too many commands at once – extra ones were skipped.")
            break
        handled += 1
        try:
            handle(msg.get("text") or "")
        except ValueError as e:
            t.send_telegram(f"❌ {t.esc(e)}")
        except Exception as e:  # keep going; report to the user
            t.send_telegram(f"❌ Command failed: <code>{t.esc(type(e).__name__)}</code>: {t.esc(str(e)[:200])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
