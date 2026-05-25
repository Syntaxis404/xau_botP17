"""
telegram_alerts.py
──────────────────
Enhanced Telegram alert templates for every trade lifecycle event.

Each function builds a structured, emoji-rich message and sends it via
telegram_bot.send_message(). All functions are safe to call even if
Telegram is not configured — they silently no-op.

Lifecycle alerts:
  signal_detected()       — Strategy fired a signal
  validating()            — Running pre-flight safety checks
  validation_failed()     — Trade rejected before being sent
  order_sent()            — Order submitted to MT5
  order_confirmed()       — Broker confirmed order with ticket
  position_open()         — Trade is live and being managed
  sl_moved()              — Stop-loss trailed to new level
  exit_triggered()        — TP or SL hit — position about to close
  trade_closed_tp()       — Trade closed at take-profit
  trade_closed_sl()       — Trade closed at stop-loss
  emergency_close()       — Force-close executed
  execution_error()       — MT5 order failed
  protection_activated()  — Risk / cooldown / safety protection triggered
  monitor_session_start() — First-market-open monitoring started
  monitor_anomaly()       — Anomaly detected during monitoring

Usage:
    from telegram_alerts import (
        signal_detected, order_confirmed, trade_closed_tp, execution_error
    )

    signal_detected(signal="BUY", price=3350.0, score=78, strategy="trend_following")
    order_confirmed(signal="BUY", ticket=123456, fill_px=3350.30, sl=3338.0, tp=3380.0, volume=0.05)
    trade_closed_tp(ticket=123456, signal="BUY", entry=3350.30, close=3380.0, pnl_usd=14.85)
"""

from __future__ import annotations

from datetime import datetime, timezone

from telegram_bot import send_message
from config import MT5_TELEGRAM_ALERTS


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _send(text: str) -> None:
    """Send only if MT5 Telegram alerts are enabled."""
    if MT5_TELEGRAM_ALERTS:
        send_message(text)


def _mode_tag(mode: str) -> str:
    return "🟢 DEMO LIVE" if mode == "demo_live" else "🔵 SIMULATION"


# ── Lifecycle alerts ──────────────────────────────────────────────────────────

def signal_detected(
    signal:      str,
    price:       float,
    score:       float | None = None,
    strategy:    str | None   = None,
    session:     str | None   = None,
    regime:      str | None   = None,
    mode:        str          = "simulation",
    sl_distance: float | None = None,
) -> None:
    """Signal detected — pre-validation."""
    icon          = "🟢" if signal == "BUY" else "🔴"
    score_line    = f"🏅 Score:      {score:.0f}/100\n" if score is not None else ""
    strategy_line = f"🧠 Strategy:  {strategy}\n" if strategy else ""
    regime_line   = f"🌐 Regime:    {regime}\n" if regime else ""
    session_line  = f"🕐 Session:   {session}\n" if session else ""

    # ── Personalized sizing block (from user_profile, non-blocking) ───────────
    profile_line = ""
    try:
        from user_profile import get_personalized_sizing
        sl_dist = sl_distance if sl_distance and sl_distance > 0 else None
        sizing  = get_personalized_sizing(price=price, sl_distance=sl_dist)
        lot_part = (
            f" → {sizing['suggested_lot']:.2f} lots"
            if "suggested_lot" in sizing else ""
        )
        profile_line = (
            f"💼 Tu perfil:  {sizing['risk_icon']} {sizing['risk_label']} "
            f"({sizing['risk_pct']}%  ${sizing['risk_amount']:,.2f} riesgo{lot_part})\n"
        )
    except Exception:
        pass

    _send(
        f"{icon} SIGNAL DETECTED — {signal} XAUUSD\n\n"
        f"🏷 Mode:      {_mode_tag(mode)}\n"
        f"💰 Price:     {price:.2f}\n"
        f"{strategy_line}"
        f"{score_line}"
        f"{regime_line}"
        f"{session_line}"
        f"{profile_line}"
        f"⚙️ Status:    Running safety validation…\n"
        f"⏰ {_ts()}"
    )


def validation_failed(
    signal:   str,
    price:    float,
    reasons:  list[str],
    gates:    dict[str, bool] | None = None,
    mode:     str = "simulation",
) -> None:
    """Trade rejected by safety validation before reaching MT5."""
    icon       = "🟢" if signal == "BUY" else "🔴"
    reason_txt = "\n".join(f"  ❌ {r}" for r in reasons[:5])
    gates_txt  = ""
    if gates:
        failed = [k for k, v in gates.items() if not v]
        gates_txt = "\n🔍 Failed gates: " + ", ".join(failed) + "\n"

    _send(
        f"🚫 TRADE REJECTED — VALIDATION FAILED\n\n"
        f"🏷 Mode:     {_mode_tag(mode)}\n"
        f"{icon} Signal:   {signal} @ {price:.2f}\n"
        f"\n⛔ Block Reasons:\n{reason_txt}\n"
        f"{gates_txt}"
        f"\n⏰ {_ts()}"
    )


def order_sent(
    signal:   str,
    price:    float,
    sl:       float,
    tp:       float,
    volume:   float,
    strategy: str | None = None,
    mode:     str = "simulation",
) -> None:
    """Order submitted to MT5 — awaiting broker confirmation."""
    icon = "🟢" if signal == "BUY" else "🔴"
    _send(
        f"📤 ORDER SENT TO MT5\n\n"
        f"🏷 Mode:       {_mode_tag(mode)}\n"
        f"{icon} Signal:    {signal} XAUUSD\n"
        f"💰 Price:      {price:.2f}\n"
        f"🛑 SL:         {sl:.2f}\n"
        f"🎯 TP:         {tp:.2f}\n"
        f"📦 Volume:     {volume} lots\n"
        f"🧠 Strategy:  {strategy or 'auto'}\n"
        f"⌛ Awaiting broker confirmation…\n"
        f"⏰ {_ts()}"
    )


def order_confirmed(
    signal:    str,
    ticket:    int,
    fill_px:   float,
    sl:        float,
    tp:        float,
    volume:    float,
    latency_ms: float = 0.0,
    slippage_pts: float | None = None,
    mode:      str = "simulation",
) -> None:
    """Broker confirmed order — position is now live."""
    icon     = "🟢" if signal == "BUY" else "🔴"
    slip_line = ""
    if slippage_pts is not None:
        slip_icon = "✅" if abs(slippage_pts) <= 2 else "⚠️"
        slip_line = f"{slip_icon} Slippage:   {slippage_pts:+.2f} pts\n"

    _send(
        f"✅ ORDER CONFIRMED — POSITION LIVE\n\n"
        f"🏷 Mode:       {_mode_tag(mode)}\n"
        f"🆔 Ticket:     #{ticket}\n"
        f"{icon} Signal:    {signal} XAUUSD\n"
        f"💰 Fill Price: {fill_px:.2f}\n"
        f"🛑 SL:         {sl:.2f}\n"
        f"🎯 TP:         {tp:.2f}\n"
        f"📦 Volume:     {volume} lots\n"
        f"{slip_line}"
        f"⚡ Latency:   {latency_ms:.0f} ms\n"
        f"📊 Status:    POSITION_OPEN — Monitoring started\n"
        f"⏰ {_ts()}"
    )


def sl_moved(
    ticket:    int,
    signal:    str,
    old_sl:    float,
    new_sl:    float,
    price:     float,
    mode:      str = "simulation",
) -> None:
    """Stop-loss was moved (trailing SL)."""
    moved_pts = round(abs(new_sl - old_sl), 2)
    icon = "🟢" if signal == "BUY" else "🔴"
    _send(
        f"🛡 SL MOVED — TRAILING STOP\n\n"
        f"🏷 Mode:    {_mode_tag(mode)}\n"
        f"🆔 Ticket:  #{ticket}\n"
        f"{icon} Signal: {signal} XAUUSD\n"
        f"💰 Price:   {price:.2f}\n"
        f"📍 Old SL:  {old_sl:.2f}\n"
        f"📍 New SL:  {new_sl:.2f}  (+{moved_pts} pts)\n"
        f"⏰ {_ts()}"
    )


def trade_closed_tp(
    ticket:    int,
    signal:    str,
    entry:     float,
    close_px:  float,
    pnl_usd:   float,
    volume:    float = 0.0,
    strategy:  str | None = None,
    latency_ms: float = 0.0,
    mode:      str = "simulation",
) -> None:
    """Position closed at take-profit (WIN)."""
    pts = round(close_px - entry if signal == "BUY" else entry - close_px, 2)
    _send(
        f"🎯 TRADE CLOSED — WIN ✅\n\n"
        f"🏷 Mode:        {_mode_tag(mode)}\n"
        f"🆔 Ticket:      #{ticket}\n"
        f"📌 Direction:   {signal} XAUUSD\n"
        f"💰 Entry:       {entry:.2f}\n"
        f"🏁 Close:       {close_px:.2f}\n"
        f"📦 Volume:      {volume} lots\n"
        f"🧠 Strategy:   {strategy or 'auto'}\n"
        f"🎯 Result:      TP Hit\n"
        f"📈 P&L Points:  +{pts:.2f} pts\n"
        f"🟢 P&L USD:     +${pnl_usd:.2f}\n"
        f"⚡ Latency:     {latency_ms:.0f} ms\n"
        f"⏰ {_ts()}"
    )


def trade_closed_sl(
    ticket:    int,
    signal:    str,
    entry:     float,
    close_px:  float,
    pnl_usd:   float,
    volume:    float = 0.0,
    strategy:  str | None = None,
    latency_ms: float = 0.0,
    mode:      str = "simulation",
) -> None:
    """Position closed at stop-loss (LOSS)."""
    pts = round(close_px - entry if signal == "BUY" else entry - close_px, 2)
    _send(
        f"🛑 TRADE CLOSED — LOSS ❌\n\n"
        f"🏷 Mode:        {_mode_tag(mode)}\n"
        f"🆔 Ticket:      #{ticket}\n"
        f"📌 Direction:   {signal} XAUUSD\n"
        f"💰 Entry:       {entry:.2f}\n"
        f"🏁 Close:       {close_px:.2f}\n"
        f"📦 Volume:      {volume} lots\n"
        f"🧠 Strategy:   {strategy or 'auto'}\n"
        f"🛑 Result:      SL Hit\n"
        f"📉 P&L Points:  {pts:.2f} pts\n"
        f"🔴 P&L USD:     -${abs(pnl_usd):.2f}\n"
        f"⚡ Latency:     {latency_ms:.0f} ms\n"
        f"⏰ {_ts()}"
    )


def emergency_close(
    ticket:  int,
    signal:  str,
    price:   float,
    reason:  str,
    pnl_usd: float = 0.0,
    mode:    str = "simulation",
) -> None:
    """Position force-closed by safety system."""
    _send(
        f"⚡ EMERGENCY CLOSE EXECUTED\n\n"
        f"🏷 Mode:    {_mode_tag(mode)}\n"
        f"🆔 Ticket:  #{ticket}\n"
        f"📌 Signal:  {signal} XAUUSD\n"
        f"💰 Price:   {price:.2f}\n"
        f"⚠️ Reason:  {reason}\n"
        f"{'🟢' if pnl_usd >= 0 else '🔴'} P&L: "
        f"{'+' if pnl_usd >= 0 else ''}{pnl_usd:.2f} USD\n"
        f"⏰ {_ts()}"
    )


def execution_error(
    signal:        str,
    price:         float,
    volume:        float,
    error_message: str,
    retcode:       int | None = None,
    broker_comment: str | None = None,
    latency_ms:    float = 0.0,
    mode:          str = "simulation",
) -> None:
    """Order failed at the MT5/broker level."""
    retcode_line = f"🔢 Retcode:   {retcode}\n" if retcode is not None else ""
    broker_line  = f"💬 Broker:    {broker_comment}\n" if broker_comment else ""

    _send(
        f"💥 EXECUTION ERROR — ORDER FAILED\n\n"
        f"🏷 Mode:     {_mode_tag(mode)}\n"
        f"📌 Signal:   {signal} XAUUSD\n"
        f"💰 Price:    {price:.2f}\n"
        f"📦 Volume:   {volume} lots\n"
        f"❗ Error:    {error_message}\n"
        f"{retcode_line}"
        f"{broker_line}"
        f"⚡ Latency:  {latency_ms:.0f} ms\n"
        f"🔁 Action:   Retrying next cycle\n"
        f"⏰ {_ts()}"
    )


def protection_activated(
    protection_type: str,    # "risk" | "cooldown" | "safe_mode" | "news"
    reason:          str,
    details:         str | None = None,
    mode:            str = "simulation",
) -> None:
    """Risk protection or cooldown triggered — no trade will be placed."""
    icons = {
        "risk":      "🛡",
        "cooldown":  "⏳",
        "safe_mode": "🔒",
        "news":      "📰",
    }
    icon     = icons.get(protection_type, "⚠️")
    type_tag = protection_type.upper().replace("_", " ")
    details_line = f"\n📋 Details:  {details}" if details else ""

    _send(
        f"{icon} {type_tag} PROTECTION ACTIVE — No trade\n\n"
        f"🏷 Mode:    {_mode_tag(mode)}\n"
        f"⚠️ Reason:  {reason}"
        f"{details_line}\n"
        f"⏰ {_ts()}"
    )


def monitor_session_start(
    session:  str,
    price:    float,
    mode:     str = "simulation",
) -> None:
    """First-market-open monitoring activated."""
    _send(
        f"🔭 FIRST-MARKET MONITORING ACTIVE\n\n"
        f"🏷 Mode:    {_mode_tag(mode)}\n"
        f"🕐 Session: {session}\n"
        f"💰 Price:   {price:.2f}\n"
        f"📊 All signals and executions being recorded\n"
        f"⏰ {_ts()}"
    )


def monitor_anomaly(description: str, mode: str = "simulation") -> None:
    """Anomaly detected during monitoring session."""
    _send(
        f"⚠️ MONITORING ANOMALY DETECTED\n\n"
        f"🏷 Mode:    {_mode_tag(mode)}\n"
        f"📋 Detail:  {description}\n"
        f"⏰ {_ts()}"
    )


def paper_sim_vs_real(
    signal:          str,
    expected_price:  float,
    actual_price:    float,
    slippage_pts:    float,
    mode:            str = "simulation",
) -> None:
    """Paper trading simulation result vs actual execution comparison."""
    verdict  = "✅ Match" if abs(slippage_pts) <= 2 else "⚠️ Discrepancy"
    _send(
        f"🔬 PAPER vs REAL COMPARISON\n\n"
        f"🏷 Mode:         {_mode_tag(mode)}\n"
        f"📌 Signal:       {signal} XAUUSD\n"
        f"🎯 Expected:     {expected_price:.2f}\n"
        f"💰 Actual Fill:  {actual_price:.2f}\n"
        f"📐 Slippage:     {slippage_pts:+.2f} pts\n"
        f"📊 Verdict:      {verdict}\n"
        f"⏰ {_ts()}"
    )
