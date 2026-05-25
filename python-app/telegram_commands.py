"""
telegram_commands.py
────────────────────
Telegram Institutional Signal Assistant — interactive command processor.

Polls incoming Telegram messages via getUpdates (long-poll with a short
timeout so the bot loop is never blocked) and dispatches user commands
to the appropriate handler.

Supported commands (/ prefix is optional, case-insensitive):
  /start                         — Welcome message + help
  /help                          — Full command reference
  /status                        — Live bot status, P&L, regime, risk profile
  /capital  <amount>             — Set account capital (e.g. /capital 5000)
  /risk     conservative         — Switch to conservative risk (0.5%)
  /risk     moderate             — Switch to moderate risk    (1.0%)
  /risk     aggressive           — Switch to aggressive risk  (2.0%)

Offset tracking (prevents re-processing old messages) is persisted in
trades/telegram_commands_state.json so it survives restarts.

Integration with the watchdog (non-blocking):
    from telegram_commands import poll_and_process
    poll_and_process()   # call once per cycle; returns immediately

Requires: telegram_bot.py, user_profile.py, config.py
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

import requests

from config import TOKEN, CHAT_ID, TRADES_DIR
from telegram_bot import send_message
from user_profile import (
    load_profile, update_capital, update_risk_profile,
    register_chat_id, get_personalized_sizing,
    format_profile_summary, RISK_PRESETS,
)

# ── State file (offset tracking) ─────────────────────────────────────────────
_CMD_STATE_FILE = os.path.join(TRADES_DIR, "telegram_commands_state.json")

# How long (seconds) to wait for new messages in each getUpdates call.
# Keep this short so it does not block the bot cycle.
_POLL_TIMEOUT = 3


# ── Helpers ───────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _load_state() -> dict[str, Any]:
    try:
        with open(_CMD_STATE_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {"offset": 0}


def _save_state(state: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(_CMD_STATE_FILE)), exist_ok=True)
    tmp = _CMD_STATE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, _CMD_STATE_FILE)


def _reply(text: str) -> None:
    """Send a reply to the configured Telegram chat."""
    try:
        send_message(text)
    except Exception as e:
        print(f"[TelegramCmd] Reply failed: {e}")


def _parse_command(text: str) -> tuple[str, list[str]]:
    """
    Parse a message into (command, args).

    '/capital 5000' → ('capital', ['5000'])
    'risk aggressive' → ('risk', ['aggressive'])
    '/HELP' → ('help', [])
    'random text' → ('', [])
    """
    text = text.strip()
    if not text:
        return "", []

    # Strip leading "/" and normalise to lowercase
    if text.startswith("/"):
        text = text[1:]

    parts = text.lower().split()
    # Remove @botname suffix (e.g. /status@MyBot)
    if parts:
        parts[0] = parts[0].split("@")[0]
    if not parts:
        return "", []
    return parts[0], parts[1:]


# ── Handlers ──────────────────────────────────────────────────────────────────

def _handle_start(_args: list[str]) -> None:
    _reply(
        "🤖 XAUUSD Institutional Signal Assistant\n"
        "─────────────────────────────────\n\n"
        "Hola 👋 Soy tu asistente de señales institucionales para XAU/USD.\n\n"
        "Te envío alertas de trading en tiempo real y puedes personalizar "
        "tu perfil de riesgo directamente desde aquí.\n\n"
        "Comandos disponibles:\n"
        "  /status   — Estado del bot y P&L actual\n"
        "  /capital <monto>   — Definir tu capital (ej: /capital 5000)\n"
        "  /risk conservative | moderate | aggressive\n"
        "  /help   — Referencia completa\n\n"
        f"⏰ {_now()}"
    )


def _handle_help(_args: list[str]) -> None:
    _reply(
        "📖 COMANDOS DISPONIBLES\n"
        "─────────────────────────────────\n\n"
        "📊 /status\n"
        "   Estado en tiempo real: bot, P&L, régimen, perfil\n\n"
        "💰 /capital <monto>\n"
        "   Define tu capital (USD). Ejemplo: /capital 10000\n"
        "   Actualiza el lotaje sugerido automáticamente.\n\n"
        "🎯 /risk <nivel>\n"
        "   Perfil de riesgo por operación:\n"
        "   • conservative → 0.5% por trade\n"
        "   • moderate     → 1.0% por trade  (por defecto)\n"
        "   • aggressive   → 2.0% por trade\n"
        "   Ejemplo: /risk moderate\n\n"
        "❓ /help\n"
        "   Muestra este mensaje.\n\n"
        "💡 El prefijo / es opcional — puedes escribir 'status' o '/status'.\n"
        f"⏰ {_now()}"
    )


def _handle_status(_args: list[str]) -> None:
    """Read available state files and compose a live status message."""

    # ── Bot runtime state ─────────────────────────────────────────────────────
    bot_status   = "desconocido"
    last_cycle   = "—"
    uptime       = "—"
    cycle_count  = "—"
    try:
        rt_file = os.path.join(TRADES_DIR, "runtime_state.json")
        with open(rt_file) as fh:
            rt = json.load(fh)
        st_map = {
            "running":  "✅ En ejecución",
            "paused":   "⏸ Pausado",
            "stopped":  "🛑 Detenido",
            "crashed":  "💥 Error",
            "starting": "🔄 Iniciando",
        }
        bot_status  = st_map.get(rt.get("status", ""), f"? {rt.get('status','')}")
        cycle_count = rt.get("successful_cycles", rt.get("restart_count", "—"))
        if rt.get("started_at"):
            uptime = rt["started_at"]
    except Exception:
        pass

    try:
        lc_file = os.path.join(TRADES_DIR, "last_cycle.json")
        with open(lc_file) as fh:
            lc = json.load(fh)
        last_cycle = lc.get("timestamp", lc.get("time", "—"))
        if last_cycle and len(last_cycle) > 16:
            last_cycle = last_cycle[:16] + " UTC"
    except Exception:
        pass

    # ── Risk / P&L ────────────────────────────────────────────────────────────
    balance      = "—"
    daily_pnl    = "—"
    daily_pnl_pct = ""
    open_trades  = 0
    try:
        rs_file = os.path.join(TRADES_DIR, "risk_state.json")
        with open(rs_file) as fh:
            rs = json.load(fh)
        bal = rs.get("balance", rs.get("current_balance"))
        if bal is not None:
            balance = f"${float(bal):,.2f}"
        dpnl = rs.get("daily_pnl")
        if dpnl is not None:
            dpnl_f = float(dpnl)
            sign   = "+" if dpnl_f >= 0 else ""
            daily_pnl = f"{sign}${dpnl_f:,.2f}"
            bal_f = float(bal) if bal else 0
            if bal_f > 0:
                daily_pnl_pct = f"  ({sign}{dpnl_f/bal_f*100:.2f}%)"
    except Exception:
        pass

    try:
        mt5_file = os.path.join(TRADES_DIR, "mt5_state.json")
        with open(mt5_file) as fh:
            ms = json.load(fh)
        open_trades = len(ms.get("open_positions", []))
        if balance == "—":
            bal2 = ms.get("balance")
            if bal2:
                balance = f"${float(bal2):,.2f}"
    except Exception:
        pass

    # ── Market regime ─────────────────────────────────────────────────────────
    regime     = "—"
    volatility = ""
    try:
        adv_file = os.path.join(TRADES_DIR, "risk_advanced.json")
        with open(adv_file) as fh:
            adv = json.load(fh)
        regime     = adv.get("regime", "—")
        volatility = adv.get("volatility", "")
        if volatility:
            volatility = f" / {volatility}"
    except Exception:
        pass

    # ── Active strategy ───────────────────────────────────────────────────────
    active_strategy = "—"
    try:
        ss_file = os.path.join(TRADES_DIR, "strategy_stats.json")
        with open(ss_file) as fh:
            ss = json.load(fh)
        active = ss.get("last_selected") or ss.get("active_strategy")
        if active:
            active_strategy = active
    except Exception:
        pass

    # ── User profile ──────────────────────────────────────────────────────────
    profile = load_profile()
    prof_summary = format_profile_summary(profile)

    _reply(
        f"📊 ESTADO DEL BOT — XAUUSD\n"
        f"─────────────────────────────────\n\n"
        f"🤖 Estado:       {bot_status}\n"
        f"💰 Balance:      {balance}\n"
        f"📈 P&L hoy:      {daily_pnl}{daily_pnl_pct}\n"
        f"📂 Posiciones:   {open_trades} abierta(s)\n"
        f"🕐 Último ciclo: {last_cycle}\n"
        f"🌐 Régimen:      {regime}{volatility}\n"
        f"🧠 Estrategia:   {active_strategy}\n\n"
        f"── Tu perfil ───────────────────────\n"
        f"{prof_summary}\n\n"
        f"⏰ {_now()}"
    )


def _handle_capital(args: list[str]) -> None:
    """Set user account capital."""
    if not args:
        _reply(
            "❓ Uso: /capital <monto>\n"
            "Ejemplo: /capital 5000\n\n"
            "Define tu capital para calcular el lotaje sugerido."
        )
        return

    raw = args[0].replace(",", "").replace("$", "").replace("k", "000")
    try:
        amount = float(raw)
    except ValueError:
        _reply(
            f"⚠️ No entendí el monto: '{args[0]}'\n"
            "Usa un número, por ejemplo: /capital 5000"
        )
        return

    if amount <= 0:
        _reply("⚠️ El capital debe ser mayor a cero.")
        return
    if amount > 10_000_000:
        _reply("⚠️ Monto demasiado alto. Máximo soportado: $10,000,000.")
        return

    profile = update_capital(amount)
    risk_level = profile.get("risk_profile", "moderate")
    preset     = RISK_PRESETS.get(risk_level, RISK_PRESETS["moderate"])
    risk_pct   = preset["risk_pct"]
    risk_amt   = round(amount * risk_pct / 100, 2)

    # Compute sizing with a reference XAUUSD SL distance
    # Use 1.5× ATR ≈ $15 as a typical SL distance for the example
    ref_sl   = 15.0
    ref_price = 3350.0
    sizing = get_personalized_sizing(price=ref_price, sl_distance=ref_sl)
    lot_line = ""
    if "suggested_lot" in sizing:
        lot_line = (
            f"📦 Lotaje sugerido: {sizing['suggested_lot']:.2f} lots\n"
            f"   (ref: precio ${ref_price:,.0f} | SL ${ref_sl:.0f} distancia)\n"
        )

    _reply(
        f"✅ CAPITAL ACTUALIZADO\n"
        f"─────────────────────────────────\n\n"
        f"💰 Capital:     ${amount:,.2f}\n"
        f"{preset['icon']} Perfil:      {preset['label']}  ({risk_pct}% / trade)\n"
        f"⚠️ Riesgo/trade: ${risk_amt:,.2f}\n"
        f"{lot_line}\n"
        f"Usa /risk <nivel> para cambiar el perfil de riesgo.\n"
        f"⏰ {_now()}"
    )


def _handle_risk(args: list[str]) -> None:
    """Set user risk profile."""
    valid = list(RISK_PRESETS.keys())

    if not args or args[0] not in valid:
        current = load_profile().get("risk_profile", "moderate")
        cur_preset = RISK_PRESETS.get(current, RISK_PRESETS["moderate"])
        _reply(
            f"❓ Uso: /risk <nivel>\n\n"
            f"Niveles disponibles:\n"
            + "\n".join(
                f"  {p['icon']} {name:13s} — {p['risk_pct']}% / trade  {p['description']}"
                for name, p in RISK_PRESETS.items()
            ) +
            f"\n\nActual: {cur_preset['icon']} {cur_preset['label']} "
            f"({cur_preset['risk_pct']}%)\n"
            f"Ejemplo: /risk moderate"
        )
        return

    level   = args[0]
    profile = update_risk_profile(level)
    if profile is None:
        _reply(f"⚠️ Nivel no válido: '{level}'. Usa: conservative | moderate | aggressive")
        return

    preset     = RISK_PRESETS[level]
    capital    = profile.get("capital", 10_000.0)
    risk_amt   = round(capital * preset["risk_pct"] / 100, 2)

    # Sizing with reference SL
    ref_sl    = 15.0
    ref_price = 3350.0
    sizing = get_personalized_sizing(price=ref_price, sl_distance=ref_sl)
    lot_line = ""
    if "suggested_lot" in sizing:
        lot_line = f"📦 Lotaje sugerido: {sizing['suggested_lot']:.2f} lots\n"

    _reply(
        f"{preset['icon']} PERFIL DE RIESGO ACTUALIZADO\n"
        f"─────────────────────────────────\n\n"
        f"🎯 Perfil:        {preset['label']}\n"
        f"📊 Riesgo/trade:  {preset['risk_pct']}%  (${risk_amt:,.2f})\n"
        f"💰 Capital:       ${capital:,.2f}\n"
        f"{lot_line}"
        f"\n{preset['description']}\n\n"
        f"Usa /capital <monto> para actualizar tu capital.\n"
        f"⏰ {_now()}"
    )


def _handle_unknown(cmd: str) -> None:
    _reply(
        f"❓ Comando no reconocido: '{cmd}'\n\n"
        "Usa /help para ver todos los comandos disponibles."
    )


# ── Dispatcher ────────────────────────────────────────────────────────────────

_HANDLERS = {
    "start":   _handle_start,
    "help":    _handle_help,
    "status":  _handle_status,
    "capital": _handle_capital,
    "risk":    _handle_risk,
}


def _dispatch(cmd: str, args: list[str], chat_id: str | None) -> None:
    """Route a parsed command to its handler."""
    if chat_id:
        try:
            register_chat_id(chat_id)
        except Exception:
            pass

    if not cmd:
        return

    handler = _HANDLERS.get(cmd)
    if handler:
        try:
            handler(args)
        except Exception as exc:
            print(f"[TelegramCmd] Handler '{cmd}' raised: {exc}")
            _reply(f"⚠️ Error procesando /{cmd}: {exc}")
    else:
        _handle_unknown(cmd)


# ── Poll & process (main entry point) ─────────────────────────────────────────

def poll_and_process() -> int:
    """
    Fetch new Telegram messages and dispatch any recognised commands.

    Should be called once per watchdog loop iteration.  Non-blocking —
    uses a short getUpdates timeout and returns immediately after processing.

    Returns the number of updates processed (0 if none or error).
    """
    if not TOKEN or not CHAT_ID:
        return 0

    state  = _load_state()
    offset = state.get("offset", 0)

    # ── Fetch updates ─────────────────────────────────────────────────────────
    try:
        url      = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
        params: dict[str, Any] = {"timeout": _POLL_TIMEOUT, "limit": 20}
        if offset:
            params["offset"] = offset
        resp = requests.get(url, params=params, timeout=_POLL_TIMEOUT + 2)
        data = resp.json()
    except Exception as exc:
        print(f"[TelegramCmd] getUpdates error: {exc}")
        return 0

    if not data.get("ok"):
        err = data.get("description", "unknown error")
        print(f"[TelegramCmd] getUpdates not OK: {err}")
        return 0

    updates = data.get("result", [])
    if not updates:
        return 0

    processed = 0
    for upd in updates:
        update_id = upd.get("update_id", 0)

        # Advance the offset to acknowledge this update
        new_offset = update_id + 1
        if new_offset > offset:
            offset = new_offset

        # Only process text messages
        msg = upd.get("message") or upd.get("edited_message") or {}
        text     = msg.get("text", "")
        chat     = msg.get("chat", {})
        chat_id  = str(chat.get("id", "")) if chat else ""

        # Silently ignore messages from unexpected chats
        if chat_id and CHAT_ID and str(chat_id) != str(CHAT_ID):
            print(f"[TelegramCmd] Ignoring message from unknown chat {chat_id}")
            continue

        if not text:
            continue

        cmd, args = _parse_command(text)
        if cmd:
            print(f"[TelegramCmd] Command received: /{cmd} {args}")
            _dispatch(cmd, args, chat_id or None)
            processed += 1

    # ── Persist updated offset ────────────────────────────────────────────────
    if offset != state.get("offset", 0):
        state["offset"]     = offset
        state["last_poll"]  = _now()
        _save_state(state)

    return processed
