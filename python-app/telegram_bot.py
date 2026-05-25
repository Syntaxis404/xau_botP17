"""
telegram_bot.py
───────────────
Sends messages to the configured Telegram chat.

Usage:
    from telegram_bot import send_message, test_connection
    send_message("Hello from the bot!")
    result = test_connection()
"""

import json
import os
import time
from datetime import datetime, timezone

import requests
from config import TOKEN, CHAT_ID, TRADES_DIR

STATUS_FILE = os.path.join(TRADES_DIR, "telegram_status.json")


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _write_status(connected: bool, alert_type: str = "", error: str = "") -> None:
    """Persist Telegram connectivity status so the dashboard can read it."""
    try:
        existing: dict = {}
        try:
            with open(STATUS_FILE, "r") as f:
                existing = json.load(f)
        except Exception:
            pass

        existing["connected"]          = connected
        existing["token_configured"]   = bool(TOKEN)
        existing["chat_id_configured"] = bool(CHAT_ID)
        existing["checked_at"]         = _now_utc()

        if connected:
            existing["last_alert_at"]   = _now_utc()
            existing["last_alert_type"] = alert_type or "MESSAGE"
            existing["error"]           = None
        else:
            existing["error"] = error or "Unknown error"

        with open(STATUS_FILE, "w") as f:
            json.dump(existing, f, indent=2)
    except Exception as e:
        print(f"[TELEGRAM] Could not write status file: {e}")


def send_message(text: str) -> dict:
    """
    Send a text message to the Telegram chat defined in config.py.

    Returns the Telegram API response dict.
    Silently degrades if credentials are not configured.
    """
    if not TOKEN or not CHAT_ID:
        _write_status(False, error="Token or Chat ID not configured")
        return {"ok": False, "error": "credentials_missing"}

    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    try:
        response = requests.post(
            url,
            data={"chat_id": CHAT_ID, "text": text},
            timeout=10,
        )
        data = response.json()
        if data.get("ok"):
            _write_status(True, alert_type="MESSAGE")
        else:
            _write_status(False, error=data.get("description", "API error"))
        return data
    except requests.exceptions.Timeout:
        _write_status(False, error="Request timed out")
        return {"ok": False, "error": "timeout"}
    except Exception as e:
        _write_status(False, error=str(e))
        return {"ok": False, "error": str(e)}


def test_connection() -> dict:
    """
    Send a manual test alert to verify Telegram connectivity.

    Returns:
        {"success": bool, "error": str | None, "message": str}
    """
    if not TOKEN:
        _write_status(False, error="TELEGRAM_BOT_TOKEN not set")
        return {
            "success": False,
            "error":   "TELEGRAM_BOT_TOKEN is not configured. Add it to Replit Secrets or config.py.",
        }

    if not CHAT_ID:
        _write_status(False, error="TELEGRAM_CHAT_ID not set")
        return {
            "success": False,
            "error":   "TELEGRAM_CHAT_ID is not configured. Add it to Replit Secrets or config.py.",
        }

    test_msg = (
        f"🔔 XAUUSD BOT — MANUAL TEST\n\n"
        f"✅ Telegram connection is working!\n"
        f"⏰ Tested at: {_now_utc()}\n\n"
        f"This message was sent from the dashboard Test Alert button."
    )

    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    try:
        response = requests.post(
            url,
            data={"chat_id": CHAT_ID, "text": test_msg},
            timeout=10,
        )
        data = response.json()
        if data.get("ok"):
            _write_status(True, alert_type="TEST")
            return {"success": True, "error": None}
        else:
            err = data.get("description", "Telegram API rejected the message")
            _write_status(False, error=err)
            return {"success": False, "error": err}
    except requests.exceptions.Timeout:
        _write_status(False, error="Connection timed out")
        return {"success": False, "error": "Connection timed out — check your internet or bot token."}
    except Exception as e:
        _write_status(False, error=str(e))
        return {"success": False, "error": str(e)}


# ── Standalone entry point ────────────────────────────────────────────────────

if __name__ == "__main__":
    """
    Run as: python telegram_bot.py

    Starts the Telegram command listener as a foreground process.
    Equivalent to ApplicationBuilder + run_polling() — uses long-poll
    getUpdates (timeout=30 s) for near-instant command response.

    NOTE: Do not run this at the same time as watchdog.py — both would
    call getUpdates and Telegram would report a 409 Conflict.
    Use this for standalone testing only.
    """
    import signal
    import sys
    import threading

    _DIVIDER = "─" * 52

    print(f"[Telegram] {_DIVIDER}")
    print("[Telegram] XAUUSD Institutional Signal Assistant")
    print("[Telegram] Standalone Command Listener")
    print(f"[Telegram] {_DIVIDER}")

    # ── Validate credentials ──────────────────────────────────────────────────
    if not TOKEN:
        print("[Telegram] ❌ ERROR: TELEGRAM_BOT_TOKEN not configured.")
        print("[Telegram]    Set it in Replit Secrets as TELEGRAM_BOT_TOKEN.")
        sys.exit(1)

    if not CHAT_ID:
        print("[Telegram] ❌ ERROR: TELEGRAM_CHAT_ID not configured.")
        print("[Telegram]    Set it in Replit Secrets as TELEGRAM_CHAT_ID.")
        sys.exit(1)

    masked_token = TOKEN[:8] + "..." + TOKEN[-4:]
    print(f"[Telegram] Token:    {masked_token}")
    print(f"[Telegram] Chat ID:  {CHAT_ID}")

    # ── Verify network / bot token with getMe ─────────────────────────────────
    print("[Telegram] Verifying bot token…")
    try:
        me_resp = requests.get(
            f"https://api.telegram.org/bot{TOKEN}/getMe",
            timeout=10,
        )
        me_data = me_resp.json()
        if me_data.get("ok"):
            bot_info = me_data.get("result", {})
            bot_name = bot_info.get("username", "unknown")
            print(f"[Telegram] ✅ Token valid — bot: @{bot_name}")
        else:
            desc = me_data.get("description", "unknown error")
            print(f"[Telegram] ❌ Token rejected by Telegram: {desc}")
            sys.exit(1)
    except Exception as _verify_err:
        print(f"[Telegram] ❌ Could not reach Telegram API: {_verify_err}")
        print("[Telegram]    Check your internet connection and try again.")
        sys.exit(1)

    # ── Load command listener ─────────────────────────────────────────────────
    try:
        from telegram_commands import TelegramCommandListener
    except ImportError as _imp_err:
        print(f"[Telegram] ❌ Could not import TelegramCommandListener: {_imp_err}")
        sys.exit(1)

    _listener = TelegramCommandListener()
    _stop_main = threading.Event()

    def _handle_signal(sig, _frame):
        print(f"\n[Telegram] Signal {sig} received — stopping listener…")
        _stop_main.set()

    signal.signal(signal.SIGINT,  _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    # ── Start ─────────────────────────────────────────────────────────────────
    print(f"[Telegram] {_DIVIDER}")
    print("[Telegram] Telegram bot started")
    _listener.start()
    print("[Telegram] Polling active — long-poll timeout 30 s")
    print("[Telegram] Commands: /start  /help  /status  /capital  /risk")
    print("[Telegram] Press Ctrl+C to stop.")
    print(f"[Telegram] {_DIVIDER}")

    # ── Startup notification to Telegram ─────────────────────────────────────
    try:
        send_message(
            f"🤖 Command Listener Online\n"
            f"{'─'*30}\n"
            f"✅ Polling active\n"
            f"⏰ {_now_utc()}\n\n"
            f"Escribe /help para ver los comandos disponibles."
        )
        print("[Telegram] Startup notification sent.")
    except Exception as _notif_err:
        print(f"[Telegram] Could not send startup notification: {_notif_err}")

    # ── Keep process alive ────────────────────────────────────────────────────
    try:
        while not _stop_main.is_set():
            # Restart listener thread if it died unexpectedly
            if not _listener.is_alive():
                print("[Telegram] ⚠️  Listener thread died — restarting…")
                _listener.start()
            time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        print("[Telegram] Stopping listener…")
        _listener.stop(timeout=5.0)
        print("[Telegram] Stopped cleanly.")
