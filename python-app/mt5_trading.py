"""
mt5_trading.py
──────────────
MT5 demo trading engine for XAUUSD.

Mirrors the logic of paper_trading.py but executes real market orders on a
MetaTrader 5 demo account (or runs a full simulation when MT5 is unavailable).

Run once per candle close (every 5 minutes via cron/scheduler):
    python mt5_trading.py

What it does each run:
  1.  Check trading session (London / New York only)
  2.  Check the economic news calendar
  3.  Download market data & calculate indicators
  4.  Load all state files (MT5, risk engine, strategy manager, cooldown)
  5.  Connect to MT5 (or confirm simulation mode)
  6.  Check open positions — close any that hit TP / SL
  7.  Check risk-engine protection
  8.  Check cooldown protection
  9.  Select the best strategy for current market regime
  10. Generate a trade signal
  11. Run full pre-trade safety validation (execution_validator)
  12. Acquire exclusive order lock (duplicate_guard)
  13. Open a new MT5 trade if all conditions are met
  14. Validate execution result (post-execution check)
  15. Record lifecycle, detailed execution log, Telegram alerts
  16. Save state to trades/mt5_state.json

State file:  trades/mt5_state.json   — open positions, execution logs, stats
Risk file:   trades/risk_state.json  — daily drawdown / streak counters
Strategy:    trades/strategy_stats.json
Cooldown:    trades/cooldown_state.json

New instrumentation files (written by new modules):
  trades/execution_log.json       — per-attempt execution forensics
  trades/lifecycle_log.json       — trade state-machine history
  trades/market_open_monitor.json — first-session monitoring data
  trades/order_inflight.json      — in-flight order flag (auto-deleted)

MT5 mode detection (automatic):
  - If MetaTrader5 package is installed AND MT5_LOGIN / PASSWORD / SERVER are set
    in config.py → real MT5 demo execution on your broker's server.
  - Otherwise → full simulation: positions are managed in mt5_state.json using
    live price data, with all the same risk / cooldown / strategy logic.
"""

import json
import os
import time
from datetime import datetime, timezone

import mt5_connector
from config import (
    MT5_STATE_FILE,
    PAPER_STARTING_BALANCE,
    PIP_VALUE_PER_LOT,
    EMA_FAST, EMA_SLOW,
    RSI_OVERSOLD, RSI_OVERBOUGHT,
    MT5_TELEGRAM_ALERTS,
)
from indicators import current_rsi, current_ema, current_atr
from market_data import fetch_live_data
from news_filter import check_news_filter
from risk_engine import (
    load_risk_state, save_risk_state,
    calculate_lot_size, check_protection,
    record_trade_opened as risk_record_opened,
    record_trade_closed as risk_record_closed,
    format_block as risk_block,
)
from risk_management import get_session, compute_sl_tp
from telegram_bot import send_message
from regime import detect_regime
from strategies import StrategyContext
import strategy_manager
import cooldown_manager

# ── New validation / instrumentation modules (graceful fallbacks) ─────────────

try:
    from trade_lifecycle import get_tracker as _get_lifecycle_tracker
    _lifecycle_ok = True
except Exception as _e:
    print(f"[MT5] trade_lifecycle unavailable: {_e}")
    _lifecycle_ok = False

try:
    import execution_log as _exec_log
    _exec_log_ok = True
except Exception as _e:
    print(f"[MT5] execution_log unavailable: {_e}")
    _exec_log_ok = False

try:
    from duplicate_guard import OrderGuard as _OrderGuard
    from duplicate_guard import has_open_position_in_direction as _has_dup
    _dup_guard_ok = True
except Exception as _e:
    print(f"[MT5] duplicate_guard unavailable: {_e}")
    _dup_guard_ok = False

try:
    from execution_validator import SafetyValidator as _SafetyValidator
    from execution_validator import validate_execution_result as _validate_exec_result
    _exec_validator_ok = True
except Exception as _e:
    print(f"[MT5] execution_validator unavailable: {_e}")
    _exec_validator_ok = False

try:
    from market_monitor import get_monitor as _get_monitor
    _market_monitor_ok = True
except Exception as _e:
    print(f"[MT5] market_monitor unavailable: {_e}")
    _market_monitor_ok = False

try:
    import telegram_alerts as _tg
    _tg_alerts_ok = True
except Exception as _e:
    print(f"[MT5] telegram_alerts unavailable: {_e}")
    _tg_alerts_ok = False


# ── State management ─────────────────────────────────────────────────────────

def _empty_state() -> dict:
    """Return a fresh MT5 state — used when no state file exists yet."""
    return {
        "mode":              mt5_connector.get_mode(),
        "connected":         False,
        "connection_message": None,
        "account":           {},
        "open_positions":    [],
        "closed_positions":  [],
        "execution_logs":    [],
        "wins":              0,
        "losses":            0,
        "total_pnl_usd":     0.0,
        "total_executed":    0,
        "total_errors":      0,
        "last_ping_ms":      None,
        "last_connected_at": None,
        "last_updated":      None,
    }


def load_state() -> dict:
    """Load MT5 state from disk, merging any new keys from the template."""
    defaults = _empty_state()
    if not os.path.isfile(MT5_STATE_FILE):
        return defaults
    try:
        with open(MT5_STATE_FILE) as f:
            state = json.load(f)
    except (json.JSONDecodeError, OSError):
        return defaults
    for k, v in defaults.items():
        state.setdefault(k, v)
    return state


def save_state(state: dict) -> None:
    """Persist MT5 state to disk (atomic write)."""
    state["last_updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    tmp = MT5_STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, MT5_STATE_FILE)


# ── Execution log (in mt5_state.json) ─────────────────────────────────────────

def _log_entry(
    action: str,
    *,
    signal: str | None = None,
    ticket: int | None = None,
    price: float | None = None,
    volume: float | None = None,
    latency_ms: float = 0.0,
    retcode: int | None = None,
    message: str = "",
    strategy: str | None = None,
    mode: str = "simulation",
    timestamp: str | None = None,
) -> dict:
    """Build a single execution log entry dict."""
    return {
        "timestamp":  timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "action":     action,
        "signal":     signal,
        "ticket":     ticket,
        "price":      price,
        "volume":     volume,
        "latency_ms": latency_ms,
        "retcode":    retcode,
        "message":    message,
        "strategy":   strategy,
        "mode":       mode,
    }


def _append_log(state: dict, entry: dict) -> None:
    """Append an execution log entry, keeping the last 50."""
    logs = state.get("execution_logs", [])
    logs.append(entry)
    state["execution_logs"] = logs[-50:]


# ── Telegram helpers ──────────────────────────────────────────────────────────

def _send(msg: str) -> None:
    """Send a Telegram message (no-op if MT5_TELEGRAM_ALERTS is False)."""
    if MT5_TELEGRAM_ALERTS:
        send_message(msg)


def _mode_tag(mode: str) -> str:
    return "🟢 DEMO LIVE" if mode == "demo_live" else "🔵 SIMULATION"


# ── Position management ───────────────────────────────────────────────────────

def check_open_positions(
    state: dict,
    risk_state: dict,
    strategy_state: dict,
    cooldown_state: dict,
    current_price: float,
    timestamp: str,
) -> None:
    """
    Evaluate every open MT5 position against the current price.

    In simulation mode: compares price to SL/TP and closes internally.
    In live demo mode:  also compares price to SL/TP; MT5 server closes
    positions automatically, but we sync here to keep our state accurate.
    """
    still_open = []
    tracker = _get_lifecycle_tracker() if _lifecycle_ok else None

    for pos in state.get("open_positions", []):
        direction   = pos["signal"]
        entry       = pos["entry_price"]
        stop_loss   = pos["stop_loss"]
        take_profit = pos["take_profit"]
        lot         = pos.get("volume", 0.01)
        ticket      = pos["ticket"]
        strat_name  = pos.get("strategy")
        lc_id       = pos.get("lifecycle_id")

        hit_tp = hit_sl = False
        if direction == "BUY":
            hit_tp = current_price >= take_profit
            hit_sl = current_price <= stop_loss
        elif direction == "SELL":
            hit_tp = current_price <= take_profit
            hit_sl = current_price >= stop_loss

        if not (hit_tp or hit_sl):
            still_open.append(pos)
            continue

        # ── Close the position ─────────────────────────────────────────────
        close_px   = take_profit if hit_tp else stop_loss
        result_str = "WIN" if hit_tp else "LOSS"
        close_start = time.monotonic()

        close_result = mt5_connector.close_trade(
            ticket=ticket,
            volume=lot,
            signal=direction,
            price=close_px,
        )
        close_latency = (time.monotonic() - close_start) * 1000

        pnl_pts = round(
            (close_px - entry) if direction == "BUY" else (entry - close_px), 2
        )
        pnl_usd = round(pnl_pts * PIP_VALUE_PER_LOT * lot, 2)

        # Update lifetime stats
        if hit_tp:
            state["wins"] += 1
        else:
            state["losses"] += 1
        state["total_pnl_usd"] = round(state["total_pnl_usd"] + pnl_usd, 2)

        # Notify risk engine
        risk_record_closed(risk_state, pnl_usd)

        # Notify strategy manager
        if strat_name:
            strategy_manager.record_trade_result(
                strategy_state, strat_name, "W" if hit_tp else "L", pnl_usd,
            )

        # Notify cooldown manager
        cooldown_manager.record_trade_closed(cooldown_state, result_str)

        # Archive closed position
        closed_pos = {
            **pos,
            "close_price":      close_px,
            "pnl_points":       pnl_pts,
            "pnl_usd":          pnl_usd,
            "result":           result_str,
            "closed_at":        timestamp,
            "close_latency_ms": close_result.get("latency_ms", 0.0),
        }
        closed = state.get("closed_positions", [])
        closed.append(closed_pos)
        state["closed_positions"] = closed[-100:]

        # Execution log (state-embedded)
        _append_log(state, _log_entry(
            action="CLOSE",
            signal=direction, ticket=ticket,
            price=close_px, volume=lot,
            latency_ms=close_result.get("latency_ms", 0.0),
            retcode=close_result.get("retcode"),
            message=close_result.get("message", ""),
            strategy=strat_name,
            mode=close_result.get("mode", mt5_connector.get_mode()),
            timestamp=timestamp,
        ))

        # Detailed execution log
        if _exec_log_ok:
            try:
                _exec_log.log_execution(
                    trade_id=ticket,
                    action="CLOSE",
                    signal=direction,
                    requested_price=close_px,
                    executed_price=close_px,
                    sl=stop_loss,
                    tp=take_profit,
                    volume=lot,
                    latency_ms=close_result.get("latency_ms", 0.0),
                    retcode=close_result.get("retcode"),
                    broker_response=close_result.get("message", ""),
                    ticket=ticket,
                    strategy=strat_name,
                    mode=close_result.get("mode", mt5_connector.get_mode()),
                    notes=f"Close reason: {result_str}",
                )
            except Exception as _e:
                print(f"[MT5] execution_log.close error: {_e}")

        # Lifecycle transition
        if tracker and lc_id:
            try:
                close_state = "CLOSED_TP" if hit_tp else "CLOSED_SL"
                tracker.transition(lc_id, close_state, {
                    "close_price": close_px,
                    "pnl_pts":     pnl_pts,
                    "pnl_usd":     pnl_usd,
                    "result":      result_str,
                })
                tracker.save()
            except Exception as _e:
                print(f"[MT5] lifecycle transition error on close: {_e}")

        # Enhanced Telegram alert
        if _tg_alerts_ok:
            try:
                exec_mode = close_result.get("mode", mt5_connector.get_mode())
                if hit_tp:
                    _tg.trade_closed_tp(
                        ticket=ticket, signal=direction,
                        entry=entry, close_px=close_px, pnl_usd=pnl_usd,
                        volume=lot, strategy=strat_name,
                        latency_ms=close_result.get("latency_ms", 0.0),
                        mode=exec_mode,
                    )
                else:
                    _tg.trade_closed_sl(
                        ticket=ticket, signal=direction,
                        entry=entry, close_px=close_px, pnl_usd=pnl_usd,
                        volume=lot, strategy=strat_name,
                        latency_ms=close_result.get("latency_ms", 0.0),
                        mode=exec_mode,
                    )
            except Exception as _e:
                print(f"[MT5] telegram_alerts close error: {_e}")
                # Fallback to basic Telegram
                total_closed = state["wins"] + state["losses"]
                win_rate     = round(state["wins"] / total_closed * 100, 1) if total_closed else 0
                pnl_icon     = "🟢" if state["total_pnl_usd"] >= 0 else "🔴"
                mode_tag     = _mode_tag(close_result.get("mode", mt5_connector.get_mode()))
                _send(
                    f"{'✅ MT5 TRADE CLOSED — WIN' if hit_tp else '❌ MT5 TRADE CLOSED — LOSS'}\n\n"
                    f"🏷 Mode:       {mode_tag}\n"
                    f"🆔 Ticket:     #{ticket}\n"
                    f"📌 Direction:  {direction}\n"
                    f"💰 Entry:      {entry}\n"
                    f"🏁 Close:      {close_px}\n"
                    f"📦 Volume:     {lot} lots\n"
                    f"{'🎯 TP Hit' if hit_tp else '🛑 SL Hit'}\n"
                    f"{'🟢' if pnl_usd >= 0 else '🔴'} P&L: "
                    f"{'+' if pnl_usd >= 0 else ''}{pnl_usd} USD\n"
                    f"⚡ Latency:    {close_result.get('latency_ms', 0.0):.0f} ms\n\n"
                    f"── MT5 Stats ──\n"
                    f"📈 Closed:     {total_closed}\n"
                    f"✅ Wins:       {state['wins']}\n"
                    f"❌ Losses:     {state['losses']}\n"
                    f"🎯 Win Rate:   {win_rate}%\n"
                    f"{pnl_icon} Total P&L:  ${state['total_pnl_usd']}\n\n"
                    f"⏰ {timestamp}"
                )
        else:
            # No telegram_alerts module — use built-in
            total_closed = state["wins"] + state["losses"]
            win_rate     = round(state["wins"] / total_closed * 100, 1) if total_closed else 0
            pnl_icon     = "🟢" if state["total_pnl_usd"] >= 0 else "🔴"
            mode_tag     = _mode_tag(close_result.get("mode", mt5_connector.get_mode()))
            _send(
                f"{'✅ MT5 TRADE CLOSED — WIN' if hit_tp else '❌ MT5 TRADE CLOSED — LOSS'}\n\n"
                f"🏷 Mode:       {mode_tag}\n"
                f"🆔 Ticket:     #{ticket}\n"
                f"📌 Direction:  {direction}\n"
                f"💰 Entry:      {entry}\n"
                f"🏁 Close:      {close_px}\n"
                f"📦 Volume:     {lot} lots\n"
                f"{'🎯 TP Hit' if hit_tp else '🛑 SL Hit'}\n"
                f"{'🟢' if pnl_usd >= 0 else '🔴'} P&L: "
                f"{'+' if pnl_usd >= 0 else ''}{pnl_usd} USD\n"
                f"⚡ Latency:    {close_result.get('latency_ms', 0.0):.0f} ms\n\n"
                f"── MT5 Stats ──\n"
                f"📈 Closed:    {total_closed}\n"
                f"✅ Wins:      {state['wins']}\n"
                f"❌ Losses:    {state['losses']}\n"
                f"🎯 Win Rate:  {win_rate}%\n"
                f"{pnl_icon} Total P&L: ${state['total_pnl_usd']}\n\n"
                f"⏰ {timestamp}"
            )

        print(
            f"[MT5] Closed #{ticket} {direction} @ {close_px}  "
            f"P&L: {'+' if pnl_usd >= 0 else ''}{pnl_usd} USD  ({result_str})"
        )

    state["open_positions"] = still_open


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    timestamp  = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    mode_tag   = _mode_tag(mt5_connector.get_mode())
    exec_start = time.monotonic()           # total cycle timer

    # ── Market Monitor: start cycle tracking ──────────────────────────────────
    monitor = None
    if _market_monitor_ok:
        try:
            monitor = _get_monitor()
        except Exception as _e:
            print(f"[MT5] market_monitor init error: {_e}")

    # 1. Session check
    session_label, session_active = get_session()
    print(f"[MT5] Session: {session_label}")

    if not session_active:
        print("[MT5] Outside active trading session. Exiting.")
        return

    # Market monitor: begin session cycle tracking
    if monitor:
        try:
            monitor.on_cycle_start(price=0.0, session=session_label)
        except Exception as _e:
            print(f"[MT5] monitor.on_cycle_start error: {_e}")

    # 2. News filter
    print("[MT5] Checking economic calendar...")
    news_blocked, news_event, minutes_away = check_news_filter()
    if news_blocked:
        if _tg_alerts_ok:
            try:
                _tg.protection_activated(
                    "news",
                    reason=f"{news_event} in ~{minutes_away} min",
                    mode=mt5_connector.get_mode(),
                )
            except Exception:
                pass
        else:
            _send(
                f"🚫 MT5 — High-impact USD news detected — Trading paused\n\n"
                f"📰 Event:    {news_event}\n"
                f"⏱ Distance: ~{minutes_away} min\n"
                f"⏰ Time:     {timestamp}"
            )
        if monitor:
            try:
                monitor.record_block(
                    f"News filter: {news_event} in ~{minutes_away} min",
                    source="news",
                )
                monitor.on_cycle_end()
            except Exception:
                pass
        return

    # 3. Fetch market data
    print("[MT5] Downloading market data...")
    data_1h, data_15m, data_5m = fetch_live_data()
    if data_1h.empty or data_15m.empty or data_5m.empty:
        print("[MT5] Failed to fetch market data.")
        if monitor:
            try:
                monitor.record_anomaly("Market data fetch failed")
                monitor.on_cycle_end()
            except Exception:
                pass
        return

    # 4. Calculate indicators
    ema50_1h   = current_ema(data_1h["Close"],  EMA_FAST)
    ema200_1h  = current_ema(data_1h["Close"],  EMA_SLOW)
    atr        = current_atr(data_1h)
    ema50_15m  = current_ema(data_15m["Close"], EMA_FAST)
    ema200_15m = current_ema(data_15m["Close"], EMA_SLOW)
    rsi_5m     = current_rsi(data_5m["Close"])
    price      = round(data_5m["Close"].iloc[-1], 2)
    bullish_1h  = ema50_1h  > ema200_1h
    bullish_15m = ema50_15m > ema200_15m

    print(f"[MT5] Price: {price}  RSI(5M): {rsi_5m}  ATR: {atr}")

    # Update monitor with current price
    if monitor and hasattr(monitor, '_state'):
        try:
            monitor.on_cycle_start(price=price, session=session_label)
        except Exception:
            pass

    # 5. Load all state files
    mt5_state      = load_state()
    strategy_state = strategy_manager.load_state()
    cooldown_state = cooldown_manager.load_state()

    # 6. Connect to MT5 (or confirm simulation)
    conn = mt5_connector.connect()
    mt5_state["connected"]          = conn["success"]
    mt5_state["mode"]               = conn["mode"]
    mt5_state["connection_message"] = conn["message"]
    if conn["success"] and conn.get("account"):
        mt5_state["account"]        = conn["account"]
    if conn["success"]:
        mt5_state["last_connected_at"] = timestamp
    print(f"[MT5] {conn['message']}  (latency: {conn['latency_ms']:.0f} ms)")

    # Record MT5 connection event
    if monitor:
        try:
            monitor.record_mt5_event(
                connected=conn["success"],
                latency_ms=conn.get("latency_ms"),
                message=conn["message"],
            )
        except Exception:
            pass

    if conn["success"] and conn.get("account"):
        balance = conn["account"].get("balance", PAPER_STARTING_BALANCE)
    else:
        balance = mt5_connector.get_account_info().get("balance", PAPER_STARTING_BALANCE)
    risk_state = load_risk_state(balance)
    print(f"[MT5] Balance: ${balance}  Open positions: {len(mt5_state['open_positions'])}")

    if not conn["success"]:
        _send(
            f"⚠️ MT5 Connection Failed\n\n"
            f"📋 Error:  {conn['message']}\n"
            f"⏰ Time:   {timestamp}\n\n"
            f"Check your MT5_LOGIN / MT5_PASSWORD / MT5_SERVER in config.py."
        )
        _append_log(mt5_state, _log_entry(
            action="ERROR", message=f"Connection failed: {conn['message']}",
            latency_ms=conn["latency_ms"], mode=conn["mode"], timestamp=timestamp,
        ))
        if _exec_log_ok:
            try:
                _exec_log.log_error(
                    error_message=f"MT5 connection failed: {conn['message']}",
                    latency_ms=conn.get("latency_ms", 0.0),
                    mode=conn["mode"],
                )
            except Exception:
                pass
        save_state(mt5_state)
        if monitor:
            try:
                monitor.on_cycle_end()
            except Exception:
                pass
        return

    # Measure ping latency after a successful connection
    ping_ms = mt5_connector.ping()
    mt5_state["last_ping_ms"] = ping_ms
    if ping_ms is not None:
        print(f"[MT5] Ping: {ping_ms:.0f} ms")

    # 7. Detect regime
    regime_info = detect_regime(data_1h)

    # 8. Check extreme-volatility cooldown
    atr_ratio_val = regime_info.get("atr_ratio", 1.0)
    cooldown_manager.check_volatility_cooldown(cooldown_state, atr_ratio=atr_ratio_val)

    # 9. Check and close open positions (SL/TP hit)
    check_open_positions(
        mt5_state, risk_state, strategy_state, cooldown_state,
        current_price=price, timestamp=timestamp,
    )

    # 10. Risk-engine protection check
    allowed, reason = check_protection(risk_state)
    if not allowed:
        msg = (
            f"🛡 MT5 PROTECTION ACTIVE — No new trades\n\n"
            f"🏷 Mode:    {mode_tag}\n"
            f"⚠️  Reason: {reason}\n"
            f"⏰ Time:   {timestamp}\n\n"
            f"{risk_block(risk_state)}"
        )
        print(f"[MT5] Protection active: {reason}")
        if _tg_alerts_ok:
            try:
                _tg.protection_activated(
                    "risk", reason=reason,
                    details=risk_block(risk_state),
                    mode=mt5_connector.get_mode(),
                )
            except Exception:
                _send(msg)
        else:
            _send(msg)
        if _exec_log_ok:
            try:
                _exec_log.log_rejection(
                    signal=None, price=price,
                    reasons=[f"Risk protection: {reason}"],
                    source="risk",
                    mode=mt5_connector.get_mode(),
                )
            except Exception:
                pass
        if monitor:
            try:
                monitor.record_block(f"Risk protection: {reason}", source="risk")
            except Exception:
                pass
        _save_all(mt5_state, risk_state, strategy_state, cooldown_state)
        if monitor:
            try:
                monitor.on_cycle_end()
            except Exception:
                pass
        return

    # 11. Cooldown protection check
    if cooldown_manager.is_in_cooldown(cooldown_state):
        status = cooldown_manager.get_status(cooldown_state)
        cooldown_reason = status.get("reason", "?")
        mins_remaining  = status.get("minutes_remaining", 0)
        msg = (
            f"⏳ MT5 COOLDOWN ACTIVE — No new trades\n\n"
            f"🏷 Mode:      {mode_tag}\n"
            f"📋 Reason:   {cooldown_reason}\n"
            f"⏳ Remaining: {mins_remaining:.0f} min\n"
            f"⏰ Time:     {timestamp}"
        )
        print(f"[MT5] Cooldown active: {cooldown_reason}")
        if _tg_alerts_ok:
            try:
                _tg.protection_activated(
                    "cooldown",
                    reason=cooldown_reason,
                    details=f"{mins_remaining:.0f} min remaining",
                    mode=mt5_connector.get_mode(),
                )
            except Exception:
                _send(msg)
        else:
            _send(msg)
        if _exec_log_ok:
            try:
                _exec_log.log_rejection(
                    signal=None, price=price,
                    reasons=[f"Cooldown: {cooldown_reason} — {mins_remaining:.0f}min"],
                    source="cooldown",
                    mode=mt5_connector.get_mode(),
                )
            except Exception:
                pass
        if monitor:
            try:
                monitor.record_block(
                    f"Cooldown: {cooldown_reason} ({mins_remaining:.0f}min)",
                    source="cooldown",
                )
            except Exception:
                pass
        _save_all(mt5_state, risk_state, strategy_state, cooldown_state)
        if monitor:
            try:
                monitor.on_cycle_end()
            except Exception:
                pass
        return

    # 12. Strategy selection + signal generation
    selection = strategy_manager.select_strategy(
        strategy_state,
        regime=regime_info.get("regime",     "Unknown"),
        volatility=regime_info.get("volatility", "Unknown"),
    )
    print(f"[MT5] Strategy: {selection['display_name']}  — {selection['reason']}")

    if selection["strategy"] is None:
        signal = "NO TRADE"
    else:
        ctx = StrategyContext(
            price=price, rsi_5m=rsi_5m,
            bullish_1h=bullish_1h, bullish_15m=bullish_15m,
            atr=atr,
            regime=regime_info.get("regime",     "Unknown"),
            volatility=regime_info.get("volatility", "Unknown"),
            data_1h=data_1h,
        )
        signal = selection["strategy"].evaluate(ctx)

    print(f"[MT5] Signal: {signal}")

    # Record signal in monitor
    if monitor:
        try:
            monitor.record_signal(
                signal=signal,
                action="DETECTED" if signal != "NO TRADE" else "NO_TRADE",
                strategy=selection.get("name"),
                regime=regime_info.get("regime"),
            )
        except Exception:
            pass

    # 13. Duplicate position check using DuplicateGuard (enhanced)
    open_positions = mt5_state.get("open_positions", [])

    if _dup_guard_ok:
        already_open = _has_dup(open_positions, signal)
    else:
        already_open = any(p["signal"] == signal for p in open_positions)

    if signal == "NO TRADE" or already_open:
        action = "no_signal" if signal == "NO TRADE" else "duplicate"
        print(f"[MT5] No trade opened ({action}).")
        if already_open and _exec_log_ok:
            try:
                _exec_log.log_rejection(
                    signal=signal, price=price,
                    reasons=[f"Duplicate position already open in {signal} direction"],
                    source="duplicate",
                    mode=mt5_connector.get_mode(),
                )
            except Exception:
                pass
        if monitor and already_open:
            try:
                monitor.record_block(
                    f"Duplicate: {signal} position already open",
                    source="duplicate",
                )
            except Exception:
                pass
        _save_all(mt5_state, risk_state, strategy_state, cooldown_state)
        if monitor:
            try:
                monitor.on_cycle_end()
            except Exception:
                pass
        return

    # 14. Calculate SL / TP and lot size
    stop_loss, take_profit = compute_sl_tp(signal, price, atr)
    lot_info = calculate_lot_size(balance, price, stop_loss)
    volume   = lot_info["lot"]

    # ── Get spread from advanced risk state ───────────────────────────────────
    spread_pts: float | None = None
    try:
        from advanced_risk import load_state as _load_adv_state
        _adv = _load_adv_state()
        spread_pts = _adv.get("last_spread")
    except Exception:
        pass

    # ── Pre-trade safety validation (execution_validator) ─────────────────────
    validation_report = None
    if _exec_validator_ok:
        try:
            validator = _SafetyValidator()
            validation_report = validator.validate(
                signal=signal,
                price=price,
                sl=stop_loss,
                tp=take_profit,
                lot=volume,
                session_active=session_active,
                spread_pts=spread_pts,
                balance=balance,
                open_positions=open_positions,
                risk_state=risk_state,
                cooldown_state=cooldown_state,
                mt5_connected=conn["success"],
                atr=atr,
            )
            print(f"[MT5] Validation: {validation_report.summary}")

            if not validation_report.allowed:
                # Trade blocked by enhanced validator
                if _exec_log_ok:
                    try:
                        _exec_log.log_rejection(
                            signal=signal, price=price,
                            reasons=validation_report.reasons,
                            warnings=validation_report.warnings,
                            strategy=selection.get("name"),
                            session=session_label,
                            spread_pts=spread_pts,
                            mode=mt5_connector.get_mode(),
                            source="validation",
                        )
                    except Exception:
                        pass
                if _tg_alerts_ok:
                    try:
                        _tg.validation_failed(
                            signal=signal, price=price,
                            reasons=validation_report.reasons,
                            gates=validation_report.gates,
                            mode=mt5_connector.get_mode(),
                        )
                    except Exception:
                        pass
                else:
                    _send(
                        f"🚫 MT5 TRADE REJECTED — VALIDATION FAILED\n\n"
                        f"🏷 Mode:   {mode_tag}\n"
                        f"📌 Signal: {signal} @ {price}\n"
                        f"⛔ Reasons:\n"
                        + "\n".join(f"  • {r}" for r in validation_report.reasons[:5]) +
                        f"\n⏰ {timestamp}"
                    )
                if monitor:
                    try:
                        for r in validation_report.reasons:
                            monitor.record_block(r, source="validation")
                    except Exception:
                        pass
                _save_all(mt5_state, risk_state, strategy_state, cooldown_state)
                if monitor:
                    try:
                        monitor.on_cycle_end()
                    except Exception:
                        pass
                return

            # Log any warnings even when allowed
            if validation_report.warnings:
                for w in validation_report.warnings:
                    print(f"[MT5] Validation warning: {w}")
        except Exception as _e:
            print(f"[MT5] execution_validator error (non-blocking): {_e}")

    # ── Acquire exclusive order lock (duplicate_guard) ─────────────────────────
    guard = None
    lock_acquired = True   # Assume OK if guard unavailable
    if _dup_guard_ok:
        try:
            guard = _OrderGuard()
            lock_acquired = guard.acquire(
                signal=signal, price=price,
                strategy=selection.get("name"),
                timeout=5.0,
            )
        except Exception as _e:
            print(f"[MT5] duplicate_guard.acquire error (non-blocking): {_e}")

    if not lock_acquired:
        print(f"[MT5] Could not acquire order lock — skipping this cycle")
        if _exec_log_ok:
            try:
                _exec_log.log_rejection(
                    signal=signal, price=price,
                    reasons=["Order lock held by another process — skipping"],
                    source="duplicate",
                    mode=mt5_connector.get_mode(),
                )
            except Exception:
                pass
        _save_all(mt5_state, risk_state, strategy_state, cooldown_state)
        if monitor:
            try:
                monitor.on_cycle_end()
            except Exception:
                pass
        return

    # ── Start lifecycle tracking ───────────────────────────────────────────────
    lifecycle_id = None
    tracker = None
    if _lifecycle_ok:
        try:
            tracker = _get_lifecycle_tracker()
            lifecycle_id = tracker.start(
                trade_id=f"MT5-{mt5_state['total_executed'] + 1}",
                signal=signal,
                price=price,
                strategy=selection.get("name"),
                session=session_label,
                mode=mt5_connector.get_mode(),
            )
            tracker.transition(lifecycle_id, "VALIDATING", {
                "gates":    getattr(validation_report, "gates", {}),
                "warnings": getattr(validation_report, "warnings", []),
            })
            tracker.save()
        except Exception as _e:
            print(f"[MT5] lifecycle start error (non-blocking): {_e}")

    # ── Send order to MT5 ──────────────────────────────────────────────────────
    print(f"[MT5] Opening {signal} @ {price}  SL:{stop_loss}  TP:{take_profit}  Vol:{volume}")

    # Lifecycle: ORDER_SENT
    if tracker and lifecycle_id:
        try:
            tracker.transition(lifecycle_id, "ORDER_SENT", {
                "sl": stop_loss, "tp": take_profit, "volume": volume,
            })
            tracker.save()
        except Exception:
            pass

    if _tg_alerts_ok:
        try:
            _tg.order_sent(
                signal=signal, price=price,
                sl=stop_loss, tp=take_profit, volume=volume,
                strategy=selection.get("display_name"),
                mode=mt5_connector.get_mode(),
            )
        except Exception:
            pass

    order_send_time = time.monotonic()
    open_result = mt5_connector.open_trade(
        signal=signal, price=price,
        stop_loss=stop_loss, take_profit=take_profit,
        volume=volume,
        comment=f"{mt5_connector.get_active_symbol()} bot — {selection.get('name','')}"
    )
    order_round_trip_ms = (time.monotonic() - order_send_time) * 1000
    total_exec_ms       = (time.monotonic() - exec_start) * 1000

    mt5_state["total_executed"] += 1

    if not open_result["success"]:
        # ── Execution error ────────────────────────────────────────────────────
        mt5_state["total_errors"] += 1
        exec_mode = open_result.get("mode", mt5_connector.get_mode())

        # Release lock
        if guard:
            try:
                guard.release(success=False)
            except Exception:
                pass

        # Lifecycle: EXECUTION_FAILED
        if tracker and lifecycle_id:
            try:
                tracker.transition(lifecycle_id, "EXECUTION_FAILED", {
                    "retcode": open_result.get("retcode"),
                    "message": open_result.get("message", ""),
                    "latency_ms": open_result.get("latency_ms", 0.0),
                })
                tracker.save()
            except Exception:
                pass

        # State-embedded log
        _append_log(mt5_state, _log_entry(
            action="ERROR", signal=signal,
            price=price, volume=volume,
            latency_ms=open_result.get("latency_ms", 0.0),
            retcode=open_result.get("retcode"),
            message=open_result.get("message", "Unknown error"),
            strategy=selection.get("name"),
            mode=exec_mode, timestamp=timestamp,
        ))

        # Detailed execution log
        if _exec_log_ok:
            try:
                _exec_log.log_error(
                    trade_id=f"MT5-{mt5_state['total_executed']}",
                    signal=signal, price=price,
                    error_message=open_result.get("message", "Unknown error"),
                    retcode=open_result.get("retcode"),
                    broker_comment=open_result.get("broker_comment"),
                    latency_ms=open_result.get("latency_ms", 0.0),
                    strategy=selection.get("name"),
                    session=session_label,
                    mode=exec_mode,
                )
            except Exception as _e:
                print(f"[MT5] execution_log.log_error failed: {_e}")

        # Enhanced Telegram alert
        if _tg_alerts_ok:
            try:
                _tg.execution_error(
                    signal=signal, price=price, volume=volume,
                    error_message=open_result.get("message", "Unknown error"),
                    retcode=open_result.get("retcode"),
                    broker_comment=open_result.get("broker_comment"),
                    latency_ms=open_result.get("latency_ms", 0.0),
                    mode=exec_mode,
                )
            except Exception:
                _send(
                    f"❌ MT5 EXECUTION ERROR\n\n"
                    f"🏷 Mode:     {_mode_tag(exec_mode)}\n"
                    f"📌 Signal:   {signal}\n"
                    f"📦 Volume:   {volume} lots\n"
                    f"🛑 SL:       {stop_loss}\n"
                    f"🎯 TP:       {take_profit}\n"
                    f"❗ Error:    {open_result.get('message', 'Unknown error')}\n"
                    f"🔢 Retcode:  {open_result.get('retcode')}\n"
                    f"⚡ Latency:  {open_result.get('latency_ms', 0):.0f} ms\n"
                    f"⏰ Time:     {timestamp}"
                )
        else:
            _send(
                f"❌ MT5 EXECUTION ERROR\n\n"
                f"🏷 Mode:     {mode_tag}\n"
                f"📌 Signal:   {signal} {mt5_connector.get_active_symbol()}\n"
                f"📦 Volume:   {volume} lots\n"
                f"🛑 SL:       {stop_loss}\n"
                f"🎯 TP:       {take_profit}\n"
                f"❗ Error:    {open_result.get('message', 'Unknown error')}\n"
                f"🔢 Retcode:  {open_result.get('retcode')}\n"
                f"💬 Broker:   {open_result.get('broker_comment', 'N/A')}\n"
                f"⚡ Latency:  {open_result.get('latency_ms', 0):.0f} ms\n"
                f"⏰ Time:     {timestamp}"
            )

        if monitor:
            try:
                monitor.record_execution(
                    signal=signal, success=False,
                    latency_ms=open_result.get("latency_ms", 0.0),
                    price=price,
                    mode=exec_mode,
                )
            except Exception:
                pass

        print(f"[MT5] Execution error: {open_result.get('message')}")
        _save_all(mt5_state, risk_state, strategy_state, cooldown_state)
        if monitor:
            try:
                monitor.on_cycle_end()
            except Exception:
                pass
        return

    # ── Trade opened successfully ──────────────────────────────────────────────
    ticket         = open_result["ticket"]
    fill_px        = open_result["price"]
    latency        = open_result.get("latency_ms", 0.0)
    exec_mode      = open_result.get("mode", mt5_connector.get_mode())
    broker_changes = open_result.get("broker_changes", [])

    # Log any broker compatibility adjustments that were applied
    if broker_changes:
        print(f"[MT5] Broker compat adjustments applied ({len(broker_changes)}):")
        for chg in broker_changes:
            print(f"  ↳ {chg}")

    # Release lock (success)
    if guard:
        try:
            guard.release(success=True, ticket=ticket)
        except Exception:
            pass

    # Lifecycle: ORDER_CONFIRMED → POSITION_OPEN
    if tracker and lifecycle_id:
        try:
            slippage_pts = None
            if fill_px and price:
                slippage_pts = round(fill_px - price if signal == "BUY" else price - fill_px, 2)
            tracker.transition(lifecycle_id, "ORDER_CONFIRMED", {
                "ticket":       ticket,
                "sl":           stop_loss,
                "tp":           take_profit,
                "volume":       volume,
                "fill_price":   fill_px,
                "slippage_pts": slippage_pts,
                "latency_ms":   latency,
                "retcode":      open_result.get("retcode"),
            })
            tracker.transition(lifecycle_id, "POSITION_OPEN", {
                "ticket":   ticket,
                "strategy": selection.get("name"),
                "session":  session_label,
                "regime":   regime_info.get("regime"),
            })
            tracker.save()
        except Exception as _e:
            print(f"[MT5] lifecycle ORDER_CONFIRMED error: {_e}")

    # Post-execution validation
    if _exec_validator_ok:
        try:
            post_check = _validate_exec_result(
                result=open_result,
                signal=signal,
                requested_price=price,
                sl=stop_loss,
                tp=take_profit,
                volume=volume,
                symbol=mt5_connector.get_active_symbol(),
            )
            if post_check["anomalies"]:
                for anomaly in post_check["anomalies"]:
                    print(f"[MT5] ⚠️ Post-execution anomaly: {anomaly}")
                    if monitor:
                        try:
                            monitor.record_anomaly(anomaly)
                        except Exception:
                            pass
        except Exception as _e:
            print(f"[MT5] post-execution validation error: {_e}")
            post_check = {}
    else:
        post_check = {}

    # Compute slippage for logging
    slippage_pts = None
    if fill_px and price:
        slippage_pts = round(fill_px - price if signal == "BUY" else price - fill_px, 2)

    # Detailed execution log
    if _exec_log_ok:
        try:
            # Combine post-execution summary with any broker compat notes
            exec_notes = post_check.get("summary") or ""
            if broker_changes:
                compat_note = "BrokerCompat: " + "; ".join(broker_changes[:5])
                exec_notes  = f"{exec_notes} | {compat_note}".strip(" |")
            _exec_log.log_execution(
                trade_id=f"MT5-{mt5_state['total_executed']}",
                action="OPEN",
                signal=signal,
                requested_price=price,
                executed_price=fill_px,
                sl=stop_loss,
                tp=take_profit,
                volume=volume,
                latency_ms=latency,
                spread_pts=spread_pts,
                retcode=open_result.get("retcode"),
                broker_response=open_result.get("message", ""),
                ticket=ticket,
                strategy=selection.get("name"),
                session=session_label,
                mode=exec_mode,
                execution_time_ms=total_exec_ms,
                validation_checks=getattr(validation_report, "gates", {}),
                notes=exec_notes or None,
            )
        except Exception as _e:
            print(f"[MT5] execution_log.log_execution failed: {_e}")

    # Record the position (include lifecycle_id for later close tracking)
    new_position = {
        "ticket":          ticket,
        "signal":          signal,
        "entry_price":     fill_px,
        "stop_loss":       stop_loss,
        "take_profit":     take_profit,
        "volume":          volume,
        "risk_usd":        lot_info["risk_amount"],
        "session":         session_label,
        "strategy":        selection.get("name"),
        "strategy_label":  selection.get("display_name"),
        "regime":          regime_info.get("regime"),
        "regime_label":    regime_info.get("label"),
        "opened_at":       timestamp,
        "open_latency_ms": latency,
        "lifecycle_id":    lifecycle_id,   # for close tracking
        "slippage_pts":    slippage_pts,
    }
    mt5_state["open_positions"].append(new_position)

    # State-embedded execution log
    _append_log(mt5_state, _log_entry(
        action="OPEN", signal=signal,
        ticket=ticket, price=fill_px, volume=volume,
        latency_ms=latency,
        retcode=open_result.get("retcode"),
        message=open_result.get("message", ""),
        strategy=selection.get("name"),
        mode=exec_mode, timestamp=timestamp,
    ))

    # Notify risk engine, strategy manager, cooldown manager
    risk_record_opened(risk_state)
    strategy_manager.record_trade_opened(strategy_state, selection.get("name", ""))
    cooldown_manager.record_trade_opened(cooldown_state, timestamp)
    cooldown_manager.check_frequency_cooldown(cooldown_state)

    # Update average latency stat
    all_latencies = [
        e["latency_ms"]
        for e in mt5_state.get("execution_logs", [])
        if e.get("latency_ms") is not None and e.get("action") == "OPEN"
    ]
    mt5_state["avg_latency_ms"] = (
        round(sum(all_latencies) / len(all_latencies), 1) if all_latencies else 0.0
    )

    # Monitor: record execution
    if monitor:
        try:
            monitor.record_execution(
                signal=signal, success=True, ticket=ticket,
                latency_ms=latency, price=price, fill_price=fill_px,
                volume=volume, mode=exec_mode,
            )
        except Exception:
            pass

    # Enhanced Telegram alert (order confirmed)
    if _tg_alerts_ok:
        try:
            _tg.order_confirmed(
                signal=signal, ticket=ticket, fill_px=fill_px,
                sl=stop_loss, tp=take_profit, volume=volume,
                latency_ms=latency, slippage_pts=slippage_pts,
                mode=exec_mode,
            )
        except Exception as _e:
            print(f"[MT5] telegram_alerts.order_confirmed error: {_e}")
            # Fallback to full inline alert
            _send_trade_opened_alert(
                mt5_state, mode_tag, ticket, signal, fill_px, stop_loss,
                take_profit, volume, lot_info, latency, session_label,
                selection, regime_info, timestamp,
            )
    else:
        _send_trade_opened_alert(
            mt5_state, mode_tag, ticket, signal, fill_px, stop_loss,
            take_profit, volume, lot_info, latency, session_label,
            selection, regime_info, timestamp,
        )

    print(f"[MT5] Trade #{ticket} opened: {signal} {volume} lots @ {fill_px}  ({latency:.0f} ms)")

    # Persist everything
    _save_all(mt5_state, risk_state, strategy_state, cooldown_state)
    print(f"[MT5] State saved.")

    if monitor:
        try:
            monitor.on_cycle_end()
        except Exception:
            pass

    # Disconnect cleanly
    mt5_connector.disconnect()


# ── Alert helpers ─────────────────────────────────────────────────────────────

def _send_trade_opened_alert(
    mt5_state: dict,
    mode_tag: str,
    ticket: int,
    signal: str,
    fill_px: float,
    stop_loss: float,
    take_profit: float,
    volume: float,
    lot_info: dict,
    latency: float,
    session_label: str,
    selection: dict,
    regime_info: dict,
    timestamp: str,
) -> None:
    """Send the standard MT5 trade-opened Telegram alert."""
    total_closed   = mt5_state["wins"] + mt5_state["losses"]
    win_rate       = round(mt5_state["wins"] / total_closed * 100, 1) if total_closed else 0
    direction_icon = "🟢" if signal == "BUY" else "🔴"

    _send(
        f"{direction_icon} MT5 TRADE OPENED — {signal} {mt5_connector.get_active_symbol()}\n\n"
        f"🏷 Mode:        {mode_tag}\n"
        f"🆔 Ticket:      #{ticket}\n"
        f"💰 Fill Price:  {fill_px}\n"
        f"🛑 Stop Loss:   {stop_loss}\n"
        f"🎯 Take Profit: {take_profit}\n"
        f"📦 Volume:      {volume} lots\n"
        f"💵 Risk:        ${lot_info['risk_amount']}\n"
        f"⚡ Latency:     {latency:.0f} ms\n"
        f"🕐 Session:     {session_label}\n"
        f"🧠 Strategy:    {selection.get('display_name', '—')}\n"
        f"🌐 Regime:      {regime_info.get('label', '—')}\n\n"
        f"── MT5 Statistics ──\n"
        f"📂 Open:       {len(mt5_state['open_positions'])}\n"
        f"📈 Closed:     {total_closed}\n"
        f"✅ Wins:       {mt5_state['wins']}\n"
        f"❌ Losses:     {mt5_state['losses']}\n"
        f"🎯 Win Rate:   {win_rate}%\n\n"
        f"⏰ {timestamp}"
    )


# ── Save all state files ──────────────────────────────────────────────────────

def _save_all(
    mt5_state: dict,
    risk_state: dict,
    strategy_state: dict,
    cooldown_state: dict,
) -> None:
    """Persist all four state files in one call."""
    save_state(mt5_state)
    save_risk_state(risk_state)
    strategy_manager.save_state(strategy_state)
    cooldown_manager.save_state(cooldown_state)


if __name__ == "__main__":
    main()
