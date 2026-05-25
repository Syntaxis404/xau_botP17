"""
telegram_commands.py
────────────────────
Telegram Institutional Signal Assistant — professional command listener.

Architecture
────────────
A background daemon thread runs a long-poll loop against Telegram's
getUpdates API (timeout=30 s).  When a message arrives, Telegram
responds in under a second; when nothing arrives, the connection is
held for up to 30 s then released.  Either way the thread immediately
issues the next request, giving sub-3-second command latency at all
times regardless of the trading cycle state.

The thread is a daemon so it dies automatically when the process exits.
All state mutations go through atomic file writes (write→rename) so
there are no shared-memory race conditions.

Supported commands (/ prefix is optional, case-insensitive):
  /start                         — Welcome message + help
  /help                          — Full command reference
  /status                        — Live bot status, P&L, regime, profile
  /capital  <amount>             — Set account capital (e.g. /capital 5000)
  /risk     conservative         — 0.5% risk per trade
  /risk     moderate             — 1.0% risk per trade  (default)
  /risk     aggressive           — 2.0% risk per trade

Usage (from watchdog):
    from telegram_commands import TelegramCommandListener
    listener = TelegramCommandListener()
    listener.start()      # launch daemon thread
    ...
    listener.stop()       # graceful shutdown (best-effort)

Requires: telegram_bot.py, user_profile.py, config.py
"""

from __future__ import annotations

import json
import os
import threading
import time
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
    except Exception as exc:
        print(f"[TelegramCmd] Reply failed: {exc}")


def _parse_command(text: str) -> tuple[str, list[str]]:
    """
    Parse a message into (command, args).

    '/capital 5000' → ('capital', ['5000'])
    'risk aggressive' → ('risk', ['aggressive'])
    '/HELP'          → ('help', [])
    'random text'    → ('', [])
    """
    text = text.strip()
    if not text:
        return "", []
    if text.startswith("/"):
        text = text[1:]
    parts = text.lower().split()
    if parts:
        parts[0] = parts[0].split("@")[0]   # strip @botname suffix
    if not parts:
        return "", []
    return parts[0], parts[1:]


# ── Command handlers ──────────────────────────────────────────────────────────

def _handle_start(_args: list[str]) -> None:
    _reply(
        "🤖 XAUUSD Institutional Signal Assistant\n"
        "─────────────────────────────────────────\n\n"
        "Hola 👋 Soy tu asistente de señales institucionales para XAU/USD.\n\n"
        "Te envío alertas de trading de alta calidad y puedes personalizar "
        "tu perfil de riesgo directamente desde aquí.\n\n"
        "📋 Comandos disponibles:\n"
        "  /status              — Estado del bot y P&L actual\n"
        "  /signals on|off      — Activar/pausar envío de señales\n"
        "  /confidence <n>      — Umbral mínimo de confianza (0-100)\n"
        "  /stats               — Estadísticas de señales enviadas\n"
        "  /capital <monto>     — Definir tu capital\n"
        "  /risk <nivel>        — Perfil de riesgo\n"
        "  /help                — Referencia completa\n\n"
        f"⏰ {_now()}"
    )


def _handle_help(_args: list[str]) -> None:
    _reply(
        "📖 COMANDOS DISPONIBLES\n"
        "─────────────────────────────────────────\n\n"
        "📊 /status\n"
        "   Estado en tiempo real: bot, P&L, régimen, perfil\n\n"
        "📡 /signals on|off\n"
        "   Activar o pausar el envío de señales.\n"
        "   Sin argumento muestra el estado actual.\n\n"
        "🎯 /confidence <valor>\n"
        "   Umbral mínimo de confianza para enviar señales.\n"
        "   Ejemplo: /confidence 75  (recomendado: 70-80)\n"
        "   Valores más altos = menos señales, mayor precisión.\n\n"
        "📈 /stats\n"
        "   Estadísticas de señales: enviadas, TP/SL, winrate.\n\n"
        "💰 /capital <monto>\n"
        "   Define tu capital en USD.\n"
        "   Ejemplo: /capital 10000\n"
        "   Recalcula el lotaje sugerido automáticamente.\n\n"
        "⚖️ /risk <nivel>\n"
        "   Perfil de riesgo por operación:\n"
        "   🛡 conservative → 0.5% por trade\n"
        "   ⚖️ moderate     → 1.0% por trade  (por defecto)\n"
        "   🚀 aggressive   → 2.0% por trade\n"
        "   Ejemplo: /risk moderate\n\n"
        "❓ /help\n"
        "   Muestra este mensaje.\n\n"
        "💡 El prefijo / es opcional.\n"
        "   'status' y '/status' son equivalentes.\n\n"
        f"⏰ {_now()}"
    )


def _handle_status(_args: list[str]) -> None:
    """Read live state files and compose a rich status message."""

    # ── Bot runtime ───────────────────────────────────────────────────────────
    bot_status  = "desconocido"
    last_cycle  = "—"
    cycle_count = "—"
    try:
        with open(os.path.join(TRADES_DIR, "runtime_state.json")) as fh:
            rt = json.load(fh)
        st_map = {
            "running":  "✅ En ejecución",
            "paused":   "⏸ Pausado",
            "stopped":  "🛑 Detenido",
            "crashed":  "💥 Error crítico",
            "starting": "🔄 Iniciando",
        }
        bot_status  = st_map.get(rt.get("status", ""), f"? {rt.get('status','')}")
        cycle_count = str(rt.get("successful_cycles", rt.get("restart_count", "—")))
    except Exception:
        pass

    try:
        with open(os.path.join(TRADES_DIR, "last_cycle.json")) as fh:
            lc = json.load(fh)
        ts = lc.get("timestamp", lc.get("time", "—"))
        last_cycle = (ts[:16] + " UTC") if ts and len(str(ts)) > 16 else str(ts)
    except Exception:
        pass

    # ── Balance / P&L ─────────────────────────────────────────────────────────
    balance       = "—"
    daily_pnl     = "—"
    daily_pnl_pct = ""
    open_trades   = 0
    try:
        with open(os.path.join(TRADES_DIR, "risk_state.json")) as fh:
            rs = json.load(fh)
        bal = rs.get("balance", rs.get("current_balance"))
        if bal is not None:
            balance = f"${float(bal):,.2f}"
        dpnl = rs.get("daily_pnl")
        if dpnl is not None:
            dpnl_f = float(dpnl)
            sign   = "+" if dpnl_f >= 0 else ""
            daily_pnl = f"{sign}${dpnl_f:,.2f}"
            if bal and float(bal) > 0:
                daily_pnl_pct = f"  ({sign}{dpnl_f/float(bal)*100:.2f}%)"
    except Exception:
        pass

    try:
        with open(os.path.join(TRADES_DIR, "mt5_state.json")) as fh:
            ms = json.load(fh)
        open_trades = len(ms.get("open_positions", []))
        if balance == "—" and ms.get("balance"):
            balance = f"${float(ms['balance']):,.2f}"
    except Exception:
        pass

    # ── Market regime ─────────────────────────────────────────────────────────
    regime     = "—"
    volatility = ""
    try:
        with open(os.path.join(TRADES_DIR, "risk_advanced.json")) as fh:
            adv = json.load(fh)
        regime = adv.get("regime", "—")
        vol    = adv.get("volatility", "")
        if vol:
            volatility = f" / {vol}"
    except Exception:
        pass

    # ── Active strategy ───────────────────────────────────────────────────────
    active_strategy = "—"
    try:
        with open(os.path.join(TRADES_DIR, "strategy_stats.json")) as fh:
            ss = json.load(fh)
        active_strategy = ss.get("last_selected") or ss.get("active_strategy") or "—"
    except Exception:
        pass

    # ── Entry quality score ───────────────────────────────────────────────────
    quality_line = ""
    try:
        with open(os.path.join(TRADES_DIR, "entry_quality_state.json")) as fh:
            eq = json.load(fh)
        score = eq.get("last_score")
        if score is not None:
            quality_line = f"🏅 Calidad señal: {float(score):.0f}/100\n"
    except Exception:
        pass

    # ── User profile ──────────────────────────────────────────────────────────
    prof_summary = format_profile_summary()

    _reply(
        f"📊 ESTADO DEL BOT — XAU/USD\n"
        f"─────────────────────────────────────────\n\n"
        f"🤖 Estado:         {bot_status}\n"
        f"💰 Balance:        {balance}\n"
        f"📈 P&L hoy:        {daily_pnl}{daily_pnl_pct}\n"
        f"📂 Posiciones:     {open_trades} abierta(s)\n"
        f"🔁 Ciclos OK:      {cycle_count}\n"
        f"🕐 Último ciclo:   {last_cycle}\n"
        f"🌐 Régimen:        {regime}{volatility}\n"
        f"🧠 Estrategia:     {active_strategy}\n"
        f"{quality_line}"
        f"\n── Tu perfil de riesgo ─────────────────\n"
        f"{prof_summary}\n\n"
        f"⏰ {_now()}"
    )


def _handle_capital(args: list[str]) -> None:
    """Update user account capital."""
    if not args:
        _reply(
            "❓ Uso: /capital <monto>\n"
            "Ejemplo: /capital 5000\n\n"
            "Define tu capital en USD para recalcular\n"
            "el lotaje sugerido en cada señal."
        )
        return

    # Accept formats: 5000, 5,000, $5000, 5k, 5.5k
    raw = (
        args[0]
        .replace(",", "")
        .replace("$", "")
        .lower()
    )
    multiplier = 1
    if raw.endswith("k"):
        raw = raw[:-1]
        multiplier = 1_000
    if raw.endswith("m"):
        raw = raw[:-1]
        multiplier = 1_000_000
    try:
        amount = float(raw) * multiplier
    except ValueError:
        _reply(
            f"⚠️ No entendí el monto: '{args[0]}'\n\n"
            "Formatos válidos: 5000, 5k, 10000, $8500"
        )
        return

    if amount <= 0:
        _reply("⚠️ El capital debe ser mayor a cero.")
        return
    if amount > 10_000_000:
        _reply("⚠️ Monto demasiado alto. Máximo: $10,000,000.")
        return

    profile   = update_capital(amount)
    risk_level = profile.get("risk_profile", "moderate")
    preset     = RISK_PRESETS.get(risk_level, RISK_PRESETS["moderate"])
    risk_pct   = preset["risk_pct"]
    risk_amt   = round(amount * risk_pct / 100, 2)

    # Illustrative sizing using a reference SL (ATR ~$15 for XAUUSD)
    ref_sl    = 15.0
    ref_price = 3350.0
    sizing  = get_personalized_sizing(price=ref_price, sl_distance=ref_sl)
    lot_line = ""
    if "suggested_lot" in sizing:
        lot_line = (
            f"\n📦 Lotaje referencial:  {sizing['suggested_lot']:.2f} lots\n"
            f"   (precio ${ref_price:,.0f} | SL ~${ref_sl:.0f} distancia)\n"
        )

    _reply(
        f"✅ CAPITAL ACTUALIZADO\n"
        f"─────────────────────────────────────────\n\n"
        f"💰 Capital:       ${amount:,.2f}\n"
        f"{preset['icon']} Perfil:         {preset['label']}"
        f"  ({risk_pct}% / trade)\n"
        f"⚠️ Riesgo/trade:  ${risk_amt:,.2f}\n"
        f"{lot_line}\n"
        f"Usa /risk <nivel> para cambiar el perfil.\n"
        f"⏰ {_now()}"
    )


def _handle_risk(args: list[str]) -> None:
    """Update user risk profile."""
    valid = list(RISK_PRESETS.keys())

    if not args or args[0] not in valid:
        current    = load_profile().get("risk_profile", "moderate")
        cur_preset = RISK_PRESETS.get(current, RISK_PRESETS["moderate"])
        preset_lines = "\n".join(
            f"  {p['icon']} {name:<13} {p['risk_pct']}%  —  {p['description']}"
            for name, p in RISK_PRESETS.items()
        )
        _reply(
            f"❓ Uso: /risk <nivel>\n\n"
            f"Niveles disponibles:\n{preset_lines}\n\n"
            f"Actual: {cur_preset['icon']} {cur_preset['label']} "
            f"({cur_preset['risk_pct']}%)\n\n"
            f"Ejemplo: /risk moderate\n"
            f"⏰ {_now()}"
        )
        return

    level   = args[0]
    profile = update_risk_profile(level)
    if profile is None:
        _reply(
            f"⚠️ Nivel no válido: '{level}'\n"
            "Opciones: conservative | moderate | aggressive"
        )
        return

    preset   = RISK_PRESETS[level]
    capital  = float(profile.get("capital", 10_000.0))
    risk_amt = round(capital * preset["risk_pct"] / 100, 2)

    ref_sl    = 15.0
    ref_price = 3350.0
    sizing  = get_personalized_sizing(price=ref_price, sl_distance=ref_sl)
    lot_line = ""
    if "suggested_lot" in sizing:
        lot_line = (
            f"📦 Lotaje referencial: {sizing['suggested_lot']:.2f} lots\n"
            f"   (precio ${ref_price:,.0f} | SL ~${ref_sl:.0f} distancia)\n\n"
        )

    _reply(
        f"{preset['icon']} PERFIL DE RIESGO ACTUALIZADO\n"
        f"─────────────────────────────────────────\n\n"
        f"🎯 Perfil:         {preset['label']}\n"
        f"📊 Riesgo/trade:   {preset['risk_pct']}%  (${risk_amt:,.2f})\n"
        f"💰 Capital:        ${capital:,.2f}\n\n"
        f"{lot_line}"
        f"ℹ️  {preset['description']}\n\n"
        f"Usa /capital <monto> para actualizar tu capital.\n"
        f"⏰ {_now()}"
    )


def _handle_unknown(cmd: str) -> None:
    _reply(
        f"❓ Comando no reconocido: '{cmd}'\n\n"
        "Escribe /help para ver todos los comandos disponibles."
    )


# ── Signals config helpers ─────────────────────────────────────────────────────

_SIGNAL_CFG_FILE = os.path.join(TRADES_DIR, "signal_config.json")


def _load_signal_cfg() -> dict[str, Any]:
    try:
        with open(_SIGNAL_CFG_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {"signals_enabled": True, "min_confidence": 70.0}


def _save_signal_cfg(cfg: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(_SIGNAL_CFG_FILE)), exist_ok=True)
    tmp = _SIGNAL_CFG_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp, _SIGNAL_CFG_FILE)


# ── New command handlers ───────────────────────────────────────────────────────

def _handle_signals(args: list[str]) -> None:
    """Toggle signal sending on/off."""
    cfg = _load_signal_cfg()
    current = bool(cfg.get("signals_enabled", True))

    if not args:
        state_str = "✅ ACTIVAS" if current else "⏸ PAUSADAS"
        _reply(
            f"📡 SEÑALES — Estado actual: {state_str}\n\n"
            "Uso:\n"
            "  /signals on  — Activar envío de señales\n"
            "  /signals off — Pausar envío de señales\n\n"
            f"⏰ {_now()}"
        )
        return

    action = args[0].lower()
    if action in ("on", "activar", "activate", "enable"):
        cfg["signals_enabled"] = True
        _save_signal_cfg(cfg)
        _reply(
            "✅ SEÑALES ACTIVADAS\n\n"
            "A partir de ahora recibirás señales de alta calidad "
            "(HIGH / EXTREME) cuando el bot detecte un setup válido.\n\n"
            f"⏰ {_now()}"
        )
    elif action in ("off", "pausar", "pause", "disable"):
        cfg["signals_enabled"] = False
        _save_signal_cfg(cfg)
        _reply(
            "⏸ SEÑALES PAUSADAS\n\n"
            "Las señales seguirán siendo analizadas pero no se enviarán "
            "hasta que uses /signals on.\n\n"
            f"⏰ {_now()}"
        )
    else:
        _reply(
            f"❓ Opción no reconocida: '{args[0]}'\n\n"
            "Uso: /signals on  |  /signals off"
        )


def _handle_confidence(args: list[str]) -> None:
    """Set minimum confidence threshold for signal sending."""
    cfg = _load_signal_cfg()
    current_min = float(cfg.get("min_confidence", 70.0))

    if not args:
        _reply(
            f"🎯 UMBRAL DE CONFIANZA\n\n"
            f"Actual: {current_min:.0f}%\n\n"
            "Uso: /confidence <valor>\n"
            "Ejemplo: /confidence 75\n\n"
            "Rango recomendado: 60-85%\n"
            "  60-69 → Más señales, menor precisión\n"
            "  70-79 → Balance óptimo  (por defecto)\n"
            "  80-85 → Menos señales, mayor precisión\n\n"
            f"⏰ {_now()}"
        )
        return

    try:
        val = float(args[0].replace("%", ""))
    except ValueError:
        _reply(f"⚠️ Valor inválido: '{args[0]}'. Ejemplo: /confidence 75")
        return

    if val < 0 or val > 100:
        _reply("⚠️ El umbral debe estar entre 0 y 100.")
        return

    cfg["min_confidence"] = val
    _save_signal_cfg(cfg)

    tier = "EXTREME" if val >= 85 else "HIGH" if val >= 70 else "MEDIUM" if val >= 50 else "LOW"
    _reply(
        f"✅ UMBRAL ACTUALIZADO\n\n"
        f"🎯 Nuevo mínimo: {val:.0f}%\n"
        f"🏅 Tier mínimo equivalente: {tier}\n\n"
        f"Solo se enviarán señales con confianza ≥ {val:.0f}%.\n\n"
        f"⏰ {_now()}"
    )


def _handle_stats(args: list[str]) -> None:
    """Show signal performance statistics."""
    try:
        from signal_store import get_stats, get_active_signals
        stats   = get_stats()
        active  = get_active_signals()
        cfg     = _load_signal_cfg()

        total_sent = stats.get("total_sent", 0)
        total_tp   = stats.get("total_hit_tp", 0)
        total_sl   = stats.get("total_hit_sl", 0)
        total_act  = stats.get("total_active", 0)
        total_exp  = stats.get("total_expired", 0)
        winrate    = stats.get("winrate")
        avg_conf   = stats.get("avg_confidence")
        last_sig   = stats.get("last_signal_at", "—")
        analyzed   = stats.get("total_analyzed", 0)

        wr_str = f"{winrate:.1f}%" if winrate is not None else "—"
        ac_str = f"{avg_conf:.0f}%" if avg_conf is not None else "—"
        enabled_str = "✅ Activas" if cfg.get("signals_enabled", True) else "⏸ Pausadas"
        min_conf = cfg.get("min_confidence", 70.0)

        active_lines = ""
        if active:
            lines = []
            for s in active[:3]:
                d_icon = "🟢" if s["direction"] == "BUY" else "🔴"
                lines.append(
                    f"  {d_icon} #{s['id']} {s['direction']}  "
                    f"@ {s['entry_price']}  "
                    f"conf:{s['confidence']:.0f}%"
                )
            active_lines = "\n\n── Señales activas ─────────────────────\n" + "\n".join(lines)
            if len(active) > 3:
                active_lines += f"\n  ... y {len(active) - 3} más"

        _reply(
            f"📊 ESTADÍSTICAS DE SEÑALES — XAU/USD\n"
            f"─────────────────────────────────────────\n\n"
            f"📡 Estado señales:    {enabled_str}\n"
            f"🎯 Umbral confianza:  {min_conf:.0f}%\n\n"
            f"── Resumen ─────────────────────────────\n"
            f"🔍 Analizadas:        {analyzed}\n"
            f"📤 Enviadas:          {total_sent}\n"
            f"🔵 Activas:           {total_act}\n"
            f"✅ TP alcanzado:      {total_tp}\n"
            f"❌ SL alcanzado:      {total_sl}\n"
            f"⏰ Expiradas:         {total_exp}\n\n"
            f"── Rendimiento ─────────────────────────\n"
            f"🎯 Win Rate:          {wr_str}\n"
            f"📊 Confianza media:   {ac_str}\n"
            f"🕐 Última señal:      {last_sig or '—'}"
            f"{active_lines}\n\n"
            f"⏰ {_now()}"
        )

    except Exception as exc:
        _reply(
            f"⚠️ Error al leer estadísticas: {exc}\n\n"
            "El bot puede estar iniciando o las señales aún no se han generado."
        )


# ── Dispatcher ────────────────────────────────────────────────────────────────

_HANDLERS: dict[str, Any] = {
    "start":      _handle_start,
    "help":       _handle_help,
    "status":     _handle_status,
    "capital":    _handle_capital,
    "risk":       _handle_risk,
    "signals":    _handle_signals,
    "confidence": _handle_confidence,
    "stats":      _handle_stats,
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
            try:
                _reply(f"⚠️ Error interno al procesar /{cmd}.\nIntenta de nuevo.")
            except Exception:
                pass
    else:
        _handle_unknown(cmd)


# ── Background listener (long-poll thread) ────────────────────────────────────

class TelegramCommandListener:
    """
    Background daemon thread that continuously long-polls Telegram for
    incoming messages and dispatches commands to handlers.

    Long-poll (timeout=30 s) means:
    - If a message arrives:  Telegram responds immediately (<1 s latency)
    - If no message arrives: the connection is held for 30 s then released

    Either way the loop immediately issues the next request, so command
    response latency is under 3 seconds at all times.

    Thread safety: only atomic JSON file writes are used for state; no
    shared mutable objects exist between threads.
    """

    _LONG_POLL_TIMEOUT = 30    # seconds — Telegram holds idle connections
    _REQUEST_TIMEOUT   = 35    # seconds — hard requests.get() deadline
    _ERROR_SLEEP_MIN   = 5     # seconds — initial retry wait on error
    _ERROR_SLEEP_MAX   = 60    # seconds — maximum retry wait (cap)

    def __init__(self) -> None:
        self._thread:      threading.Thread | None = None
        self._stop_event:  threading.Event         = threading.Event()
        self._error_count: int                     = 0

    # ── Public API ────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Launch the background polling thread (idempotent)."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._error_count = 0
        self._thread = threading.Thread(
            target=self._run,
            name="TelegramCommandListener",
            daemon=True,
        )
        self._thread.start()
        print("[TelegramCmd] Background listener started (long-poll, 30 s timeout)")

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the thread to stop and wait for it to exit (best-effort)."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        print("[TelegramCmd] Listener stopped")

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ── Internal loop ─────────────────────────────────────────────────────────

    def _run(self) -> None:
        print("[TelegramCmd] Polling thread active")
        while not self._stop_event.is_set():
            try:
                self._poll_once()
                # Reset error counter on any successful call
                self._error_count = 0
            except Exception as exc:
                self._error_count += 1
                sleep_s = min(
                    self._ERROR_SLEEP_MIN * (2 ** min(self._error_count - 1, 3)),
                    self._ERROR_SLEEP_MAX,
                )
                print(
                    f"[TelegramCmd] Poll error (#{self._error_count}): {exc} "
                    f"— retrying in {sleep_s:.0f}s"
                )
                self._stop_event.wait(timeout=sleep_s)
        print("[TelegramCmd] Polling thread exiting")

    def _poll_once(self) -> None:
        """
        One long-poll round-trip.

        Blocks for up to _LONG_POLL_TIMEOUT seconds while waiting for
        messages.  Returns immediately after processing whatever arrived.
        """
        if not TOKEN or not CHAT_ID:
            # No credentials — sleep and wait for config to appear
            self._stop_event.wait(timeout=60)
            return

        state  = _load_state()
        offset = state.get("offset", 0)

        url    = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
        params: dict[str, Any] = {
            "timeout": self._LONG_POLL_TIMEOUT,
            "limit":   20,
        }
        if offset:
            params["offset"] = offset

        resp = requests.get(url, params=params, timeout=self._REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()

        if not data.get("ok"):
            desc = data.get("description", "unknown error")
            # 409 Conflict = another getUpdates caller is active; back off
            if "conflict" in desc.lower():
                print(f"[TelegramCmd] Conflict (another poller active?): {desc}")
                self._stop_event.wait(timeout=10)
            else:
                print(f"[TelegramCmd] getUpdates not OK: {desc}")
                self._stop_event.wait(timeout=5)
            return

        updates = data.get("result", [])
        if not updates:
            return   # long-poll returned empty — immediately re-poll

        max_id = offset - 1
        for upd in updates:
            update_id = upd.get("update_id", 0)
            if update_id > max_id:
                max_id = update_id

            # Accept both new and edited messages
            msg     = upd.get("message") or upd.get("edited_message") or {}
            text    = msg.get("text", "")
            chat    = msg.get("chat", {})
            chat_id = str(chat.get("id", "")) if chat else ""

            # Ignore messages from unknown chats (security)
            if chat_id and CHAT_ID and str(chat_id) != str(CHAT_ID):
                continue

            if not text:
                continue

            cmd, args = _parse_command(text)
            if cmd:
                print(f"[TelegramCmd] /{cmd} {args}")
                _dispatch(cmd, args, chat_id or None)

        # Acknowledge all processed updates by advancing the offset
        if max_id + 1 > offset:
            state["offset"]    = max_id + 1
            state["last_poll"] = _now()
            _save_state(state)


# ── Backward-compat shim ──────────────────────────────────────────────────────

def poll_and_process() -> int:
    """
    Single-shot poll (legacy compatibility shim).

    Performs one short getUpdates call and dispatches any pending
    commands.  Used only when the background listener cannot be started.
    Returns the number of commands processed.
    """
    if not TOKEN or not CHAT_ID:
        return 0

    state  = _load_state()
    offset = state.get("offset", 0)

    try:
        url    = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
        params: dict[str, Any] = {"timeout": 3, "limit": 20}
        if offset:
            params["offset"] = offset
        resp = requests.get(url, params=params, timeout=5)
        data = resp.json()
    except Exception as exc:
        print(f"[TelegramCmd] shim poll error: {exc}")
        return 0

    if not data.get("ok"):
        return 0

    updates  = data.get("result", [])
    if not updates:
        return 0

    processed = 0
    for upd in updates:
        update_id = upd.get("update_id", 0)
        new_off   = update_id + 1
        if new_off > offset:
            offset = new_off

        msg     = upd.get("message") or upd.get("edited_message") or {}
        text    = msg.get("text", "")
        chat    = msg.get("chat", {})
        chat_id = str(chat.get("id", "")) if chat else ""

        if chat_id and CHAT_ID and str(chat_id) != str(CHAT_ID):
            continue
        if not text:
            continue

        cmd, args = _parse_command(text)
        if cmd:
            _dispatch(cmd, args, chat_id or None)
            processed += 1

    if offset != state.get("offset", 0):
        state["offset"]    = offset
        state["last_poll"] = _now()
        _save_state(state)

    return processed
