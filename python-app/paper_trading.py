"""
paper_trading.py
────────────────
Simulated (paper) trading engine for XAUUSD with full risk management.

Runs the full strategy on live market data without risking real money.
Every trade is sized by the risk engine (`risk_engine.py`) using a fixed
percentage of account balance, and protection rules can pause trading
when daily drawdown, losing streak, or daily trade limits are hit.

State is stored in:
    trades/paper_trades.json   — open/closed trades + running P&L
    trades/risk_state.json     — daily risk counters (auto-resets at UTC midnight)

Structured logging:
    trades/last_cycle.json              — latest cycle snapshot (dashboard live feed)
    logs/cycles/YYYY-MM-DD.jsonl       — per-cycle structured log (AI dataset)
    logs/events/YYYY-MM-DD.jsonl       — runtime events
    analytics/shadow_decisions.jsonl   — shadow analysis (every signal evaluated)

Run manually or via cron:
    python paper_trading.py

What it does each run:
  1. Check trading session (London / New York)
  2. Check the economic news calendar
  3. Check the risk engine protection status
  4. Download market data & calculate indicators
  5. Update open trades (check TP / SL)
  6. Look for a new signal — open a sized trade if one is found
  7. Send Telegram updates with risk + lot size + protection info
  8. Save state to disk
"""

import json
import os
from datetime import datetime, timezone

from config import (
    PAPER_TRADES_FILE,
    PIP_VALUE_PER_LOT,
    PAPER_STARTING_BALANCE,
    EMA_FAST,
    EMA_SLOW,
)
from indicators import current_rsi, current_ema, current_atr
from market_data import fetch_live_data
from mt5_connector import get_account_info
from news_filter import check_news_filter
from risk_engine import (
    load_risk_state,
    save_risk_state,
    calculate_lot_size,
    check_protection,
    record_trade_opened,
    record_trade_closed,
    format_block as risk_block,
)
from risk_management import get_session, compute_sl_tp
from telegram_bot import send_message
from regime import detect_regime
from debug_log import build_snapshot, log_snapshot, build_telegram_debug_block
from trade_score import score_trade_setup, score_telegram_line
from execution_control import evaluate_execution, record_decision, exec_telegram_line
from config import RSI_OVERSOLD, RSI_OVERBOUGHT
from strategies import StrategyContext
from signal_filter import evaluate_signal as filter_signal
import strategy_manager
import cooldown_manager
try:
    from adaptive_engine import AdaptiveEngine, format_telegram_block as adaptive_block
    _adaptive_engine_module_ok = True
except Exception as _aem_e:
    print(f"[paper_trading] adaptive_engine unavailable at import: {_aem_e}")
    _adaptive_engine_module_ok = False
    class AdaptiveEngine:  # type: ignore[no-redef]
        def __init__(self): pass
        def evaluate(self, *a, **kw): return {"mode": "NORMAL", "lot_multiplier": 1.0, "sl_multiplier": 1.5, "tp_multiplier": 2.5, "dangerous": False, "reason": "unavailable"}
        def save(self): pass
    def adaptive_block(_r): return ""  # type: ignore[misc]

try:
    from local_ai import LocalAI, format_telegram_block as ai_block
    _local_ai_module_ok = True
except Exception as _laim_e:
    print(f"[paper_trading] local_ai unavailable at import: {_laim_e}")
    _local_ai_module_ok = False
    class LocalAI:  # type: ignore[no-redef]
        def __init__(self): pass
        def calibrate(self, *a, **kw): return {"approved": True, "reason": "unavailable"}
    def ai_block(_r): return ""  # type: ignore[misc]

# ── New observability modules ──────────────────────────────────────────────────
try:
    from trade_logger import log_cycle
    _trade_logger_ok = True
except Exception as _e:
    print(f"[paper_trading] trade_logger unavailable: {_e}")
    def log_cycle(**_kw): pass
    _trade_logger_ok = False

try:
    from event_logger import (
        log_event, log_trade_opened as _log_trade_opened_ev,
        log_trade_closed as _log_trade_closed_ev,
        log_signal_blocked, log_risk_blocked, log_cooldown_activated,
        log_strategy_event,
    )
    _event_logger_ok = True
except Exception as _e:
    print(f"[paper_trading] event_logger unavailable: {_e}")
    def log_event(*a, **kw): pass
    def _log_trade_opened_ev(*a, **kw): pass
    def _log_trade_closed_ev(*a, **kw): pass
    def log_signal_blocked(*a, **kw): pass
    def log_risk_blocked(*a, **kw): pass
    def log_cooldown_activated(*a, **kw): pass
    def log_strategy_event(*a, **kw): pass
    _event_logger_ok = False

try:
    from order_validator import validate_order, format_rejection_summary
    _order_validator_ok = True
except Exception as _e:
    print(f"[paper_trading] order_validator unavailable: {_e}")
    def validate_order(**_kw):
        from dataclasses import dataclass, field
        @dataclass
        class _VR:
            allowed: bool = True
            reasons: list = field(default_factory=list)
            warnings: list = field(default_factory=list)
        return _VR()
    def format_rejection_summary(r): return "validator unavailable"
    _order_validator_ok = False

try:
    from shadow_mode import log_shadow_decision, update_shadow_outcomes
    _shadow_ok = True
except Exception as _e:
    print(f"[paper_trading] shadow_mode unavailable: {_e}")
    def log_shadow_decision(**_kw): pass
    def update_shadow_outcomes(p): return []
    _shadow_ok = False

# ── Microstructure engine (optional — bot runs fine without it) ────────────────
try:
    from microstructure import MicrostructureEngine, format_telegram_block as micro_telegram_block
    _micro_engine = MicrostructureEngine()
    _micro_ok = True
except Exception as _e:
    print(f"[paper_trading] microstructure engine unavailable: {_e}")
    _micro_engine = None
    _micro_ok = False
    def micro_telegram_block(_r): return ""

# ── Smart Entry Confirmation Engine (optional — bot runs fine without it) ──────
try:
    from entry_quality import EntryQualityEngine, format_telegram_block as eq_telegram_block
    _eq_engine = EntryQualityEngine()
    _eq_ok = True
except Exception as _eq_e:
    print(f"[paper_trading] entry_quality engine unavailable: {_eq_e}")
    _eq_engine = None
    _eq_ok = False
    def eq_telegram_block(_r): return ""

# ── Self-Learning Engine modules (all optional — bot runs fine without them) ───
try:
    from trade_memory import get_memory as _get_trade_memory
    _trade_memory_ok = True
except Exception as _e:
    print(f"[paper_trading] trade_memory unavailable: {_e}")
    _trade_memory_ok = False

try:
    from quality_grader import grade_trade as _grade_trade, record_grade as _record_grade
    _quality_grader_ok = True
except Exception as _e:
    print(f"[paper_trading] quality_grader unavailable: {_e}")
    _quality_grader_ok = False

try:
    from confidence_tracker import record_prediction as _record_confidence
    _confidence_ok = True
except Exception as _e:
    print(f"[paper_trading] confidence_tracker unavailable: {_e}")
    _confidence_ok = False

try:
    import adaptive_weights as _adaptive_weights
    _adaptive_weights_ok = True
except Exception as _e:
    print(f"[paper_trading] adaptive_weights unavailable: {_e}")
    _adaptive_weights_ok = False

# Learning engine — run every N closed trades
_LEARNING_INTERVAL = 10
_closed_since_learning = 0

def _run_learning_if_due() -> None:
    """Run one learning + filter evolution cycle if the interval has passed."""
    global _closed_since_learning
    _closed_since_learning += 1
    if _closed_since_learning < _LEARNING_INTERVAL:
        return
    _closed_since_learning = 0
    try:
        from learning_engine import run_learning_cycle
        from filter_evolution import get_filter_evolution
        ls = run_learning_cycle()
        get_filter_evolution().evolve_from_learning(ls)
        print("[paper_trading] Learning cycle completed")
    except Exception as _le:
        print(f"[paper_trading] learning_engine error: {_le}")


# ── Paper-trade state helpers ────────────────────────────────────────────────

def load_state() -> dict:
    """Load paper trading state from disk, or return a fresh state."""
    defaults = {
        "open_trades":   [],
        "closed_trades": [],
        "wins":          0,
        "losses":        0,
        "total_pnl":     0.0,
        "total_pnl_usd": 0.0,
    }
    if os.path.isfile(PAPER_TRADES_FILE):
        with open(PAPER_TRADES_FILE) as f:
            state = json.load(f)
        for k, v in defaults.items():
            state.setdefault(k, v)
        return state
    return defaults


def save_state(state: dict) -> None:
    """Persist paper trading state to disk."""
    with open(PAPER_TRADES_FILE, "w") as f:
        json.dump(state, f, indent=2)


# ── Trade management ─────────────────────────────────────────────────────────

def check_open_trades(
    state: dict, risk_state: dict, current_price: float, timestamp: str,
    strategy_state: dict | None = None,
    cooldown_state: dict | None = None,
) -> None:
    """
    Evaluate each open trade against the current price.
    Closes trades that have hit TP or SL, updates running statistics,
    feeds the result back into the risk engine, and sends a Telegram alert.
    """
    still_open = []

    for trade in state["open_trades"]:
        direction   = trade["signal"]
        entry       = trade["entry_price"]
        stop_loss   = trade["stop_loss"]
        take_profit = trade["take_profit"]
        lot         = trade.get("lot", 0.01)
        trade_id    = trade["id"]

        hit_tp = hit_sl = False
        if direction == "BUY":
            hit_tp = current_price >= take_profit
            hit_sl = current_price <= stop_loss
        elif direction == "SELL":
            hit_tp = current_price <= take_profit
            hit_sl = current_price >= stop_loss

        if not (hit_tp or hit_sl):
            still_open.append(trade)
            continue

        close_px  = take_profit if hit_tp else stop_loss
        pnl_pts   = round(
            (close_px - entry) if direction == "BUY" else (entry - close_px), 2
        )
        pnl_usd   = round(pnl_pts * PIP_VALUE_PER_LOT * lot, 2)
        result    = "WIN" if hit_tp else "LOSS"

        if hit_tp:
            state["wins"] += 1
        else:
            state["losses"] += 1
        state["total_pnl"]     = round(state["total_pnl"]     + pnl_pts, 2)
        state["total_pnl_usd"] = round(state["total_pnl_usd"] + pnl_usd, 2)

        record_trade_closed(risk_state, pnl_usd)

        strat_name = trade.get("strategy")
        if strat_name and strategy_state is not None:
            strategy_manager.record_trade_result(
                strategy_state, strat_name, "W" if hit_tp else "L", pnl_usd,
            )

        if cooldown_state is not None:
            cooldown_manager.record_trade_closed(cooldown_state, result)

        _holding_min = None
        try:
            from datetime import datetime as _dt
            _open  = _dt.strptime(trade.get("opened_at", "")[:16], "%Y-%m-%d %H:%M")
            _close = _dt.strptime(timestamp[:16], "%Y-%m-%d %H:%M")
            _holding_min = round((_close - _open).total_seconds() / 60.0, 1)
        except Exception:
            pass

        _rr = None
        try:
            _entry  = float(trade.get("entry_price", 0))
            _sl     = float(trade.get("stop_loss",   0))
            _tp     = float(trade.get("take_profit", 0))
            _sl_d   = abs(_entry - _sl)
            _tp_d   = abs(_entry - _tp)
            if _sl_d > 0:
                _rr = round(_tp_d / _sl_d, 2)
        except Exception:
            pass

        closed_trade = {
            **trade,
            "close_price":          close_px,
            "pnl_points":           pnl_pts,
            "pnl_usd":              pnl_usd,
            "result":               result,
            "closed_at":            timestamp,
            "holding_time_minutes": _holding_min,
            "computed_rr":          _rr,
        }
        state["closed_trades"].append(closed_trade)

        # ── Self-Learning Engine: log close, grade, calibrate, update weights ──
        try:
            if _trade_memory_ok:
                _mem = _get_trade_memory()
                _sl_dist = abs(float(trade.get("entry_price", 0)) - float(trade.get("stop_loss", 0))) or 10.0
                _tp_dist = abs(float(trade.get("entry_price", 0)) - float(trade.get("take_profit", 0))) or 20.0
                _spread  = trade.get("spread_pts")
                _score   = trade.get("score")
                _quality_grade = None

                if _quality_grader_ok:
                    _gr = _grade_trade(
                        result     = result,
                        score      = _score,
                        regime     = trade.get("regime", "Unknown"),
                        strategy   = trade.get("strategy", "unknown"),
                        session    = trade.get("session", "Unknown"),
                        spread_pts = _spread,
                        pnl_usd    = pnl_usd,
                        sl_dist    = _sl_dist,
                        tp_dist    = _tp_dist,
                    )
                    _quality_grade = _gr["grade"]
                    _record_grade(_gr, context={"strategy": trade.get("strategy"), "session": trade.get("session"), "result": result})

                _mem.log_closed(
                    trade_id      = trade_id,
                    result        = result,
                    exit_reason   = "TP" if hit_tp else "SL",
                    pnl_usd       = pnl_usd,
                    pnl_pts       = pnl_pts,
                    exit_price    = close_px,
                    duration_min  = _holding_min,
                    quality_grade = _quality_grade,
                )

            if _confidence_ok and trade.get("score") is not None:
                _record_confidence(
                    predicted_score = float(trade["score"]),
                    actual_win      = hit_tp,
                    strategy        = trade.get("strategy"),
                    session         = trade.get("session"),
                )

            if _adaptive_weights_ok and trade.get("strategy"):
                _adaptive_weights.record_result(trade["strategy"], win=hit_tp)

            _run_learning_if_due()
        except Exception as _sle:
            print(f"[paper_trading] Self-learning hook error: {_sle}")
        # ────────────────────────────────────────────────────────────────────────

        total_closed = state["wins"] + state["losses"]
        win_rate     = round(state["wins"] / total_closed * 100, 1) if total_closed else 0
        pnl_icon     = "🟢" if state["total_pnl_usd"] >= 0 else "🔴"

        msg = (
            f"{'✅ TRADE CLOSED — WIN' if hit_tp else '❌ TRADE CLOSED — LOSS'}\n\n"
            f"🆔 Trade ID:    #{trade_id}\n"
            f"📌 Direction:   {direction}\n"
            f"💰 Entry:       {entry}\n"
            f"🏁 Close Price: {close_px}\n"
            f"📦 Lot Size:    {lot}\n"
            f"{'🎯 TP Hit' if hit_tp else '🛑 SL Hit'}\n"
            f"{'🟢' if pnl_usd >= 0 else '🔴'} P&L: "
            f"{'+' if pnl_usd >= 0 else ''}{pnl_usd} USD "
            f"({'+' if pnl_pts >= 0 else ''}{pnl_pts} pts)\n\n"
            f"{risk_block(risk_state)}\n\n"
            f"── Running Statistics ──\n"
            f"📈 Closed Trades: {total_closed}\n"
            f"✅ Wins:          {state['wins']}\n"
            f"❌ Losses:        {state['losses']}\n"
            f"🎯 Win Rate:      {win_rate}%\n"
            f"{pnl_icon} Total P&L:    ${state['total_pnl_usd']}"
        )
        print(msg)
        send_message(msg)
        _log_trade_closed_ev(trade_id, result, pnl_usd, close_px, _holding_min)

    state["open_trades"] = still_open


def open_new_trade(
    state: dict,
    risk_state: dict,
    lot_info: dict,
    signal: str,
    price: float,
    stop_loss: float,
    take_profit: float,
    session: str,
    timestamp: str,
    regime_info: dict | None = None,
    score_result: dict | None = None,
    exec_decision: dict | None = None,
    selection: dict | None = None,
) -> None:
    """Record a new paper trade and send a Telegram alert with risk info."""
    trade_id = len(state["closed_trades"]) + len(state["open_trades"]) + 1

    trade = {
        "id":           trade_id,
        "signal":       signal,
        "entry_price":  price,
        "stop_loss":    stop_loss,
        "take_profit":  take_profit,
        "lot":          lot_info["lot"],
        "risk_usd":     lot_info["risk_amount"],
        "session":      session,
        "opened_at":    timestamp,
        "regime":       regime_info.get("regime")     if regime_info else None,
        "volatility":   regime_info.get("volatility") if regime_info else None,
        "regime_label": regime_info.get("label")      if regime_info else None,
        "score":        score_result.get("score")     if score_result else None,
        "score_grade":  score_result.get("grade")     if score_result else None,
        "score_label":  score_result.get("label")     if score_result else None,
        "strategy":      selection.get("name")         if selection else None,
        "strategy_label": selection.get("display_name") if selection else None,
    }
    regime_label = trade.get("regime_label", "")

    state["open_trades"].append(trade)
    record_trade_opened(risk_state)

    # ── Self-Learning Engine: log trade opened + record prediction ─────────────
    try:
        if _trade_memory_ok:
            _risk_s = risk_state or {}
            _mem = _get_trade_memory()
            _ema_ratio = None
            _mem.log_opened(
                trade_id           = trade_id,
                symbol             = "XAUUSD",
                mode               = "paper",
                strategy           = selection.get("name")         if selection else None,
                session            = session,
                regime_info        = regime_info,
                signal             = signal,
                price              = price,
                sl                 = stop_loss,
                tp                 = take_profit,
                lot                = lot_info.get("lot", 0.01),
                risk_usd           = lot_info.get("risk_amount", 0.0),
                score              = score_result.get("score") if score_result else None,
                score_grade        = score_result.get("grade") if score_result else None,
                trades_today       = int(_risk_s.get("trades_today", 0)),
                consecutive_losses = int(_risk_s.get("consecutive_losses", 0)),
                daily_pnl_before   = float(_risk_s.get("daily_pnl", 0.0)),
                balance            = float(_risk_s.get("balance", 10000.0)),
            )
        if _confidence_ok and score_result and score_result.get("score") is not None:
            pass  # confidence.record_prediction() is called only on close
    except Exception as _sle:
        print(f"[paper_trading] Self-learning open hook error: {_sle}")
    # ──────────────────────────────────────────────────────────────────────────

    direction_icon = "🟢" if signal == "BUY" else "🔴"
    total_closed   = state["wins"] + state["losses"]
    win_rate       = round(state["wins"] / total_closed * 100, 1) if total_closed else 0
    pnl_icon       = "🟢" if state["total_pnl_usd"] >= 0 else "🔴"

    regime_line   = f"🌐 Regime:      {regime_label}\n" if regime_label else ""
    score_line    = f"{score_telegram_line(score_result)}\n" if score_result else ""
    exec_line     = f"{exec_telegram_line(exec_decision)}\n" if exec_decision else ""
    strategy_line = f"🧠 Strategy:    {selection['display_name']}\n" if selection and selection.get("display_name") else ""

    msg = (
        f"{direction_icon} TRADE OPENED — {signal} XAUUSD\n\n"
        f"🆔 Trade ID:    #{trade_id}\n"
        f"💰 Entry:       {price}\n"
        f"🛑 Stop Loss:   {stop_loss}\n"
        f"🎯 Take Profit: {take_profit}\n"
        f"🕐 Session:     {session}\n"
        f"{strategy_line}"
        f"{regime_line}"
        f"{score_line}"
        f"{exec_line}"
        f"⏰ Time:        {timestamp}\n\n"
        f"{risk_block(risk_state, lot_info)}\n\n"
        f"── Running Statistics ──\n"
        f"📂 Open Trades:   {len(state['open_trades'])}\n"
        f"📈 Closed Trades: {total_closed}\n"
        f"✅ Wins:          {state['wins']}\n"
        f"❌ Losses:        {state['losses']}\n"
        f"🎯 Win Rate:      {win_rate}%\n"
        f"{pnl_icon} Total P&L:    ${state['total_pnl_usd']}"
    )
    print(msg)
    send_message(msg)
    _log_trade_opened_ev(
        trade_id, signal, price, stop_loss, take_profit,
        lot_info["lot"],
        strategy=selection.get("display_name", "") if selection else "",
    )


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    _spread_pts: float | None = None   # populated from advanced_risk state

    # Shared kwargs for log_cycle — built up progressively through the function
    _log_kw: dict = {}

    # ── 1. Session check ──────────────────────────────────────────────────────
    session_label, session_active = get_session()
    print(f"Session: {session_label}")
    if not session_active:
        print("Outside active trading session. Exiting.")
        log_cycle(
            action="SKIPPED_SESSION",
            session=session_label, session_active=False,
            decision="Outside trading session — no analysis performed",
        )
        log_snapshot(build_snapshot(
            cycle="paper_trading", signal="NO TRADE", action="SKIPPED_SESSION",
            indicators={}, session={"label": session_label, "active": False},
            news={"blocked": False, "event": None, "minutes_away": None},
            risk={"allowed": None, "reason": None}, timestamp=timestamp,
        ))
        return

    # ── 2. News filter ────────────────────────────────────────────────────────
    print("Checking economic calendar...")
    news_blocked, news_event, minutes_away = check_news_filter()
    if news_blocked:
        send_message(
            f"🚫 High impact USD news detected — Trading paused\n\n"
            f"📰 Event:    {news_event}\n"
            f"⏱ Distance: ~{minutes_away} min\n"
            f"⏰ Time:     {timestamp}"
        )
        log_cycle(
            action="SKIPPED_NEWS",
            session=session_label, session_active=True,
            news_blocked=True, news_event=news_event, minutes_to_news=minutes_away,
            decision=f"News filter blocked — {news_event} in ~{minutes_away}min",
            rejection_reason=f"High-impact news: {news_event}",
        )
        log_snapshot(build_snapshot(
            cycle="paper_trading", signal="NO TRADE", action="SKIPPED_NEWS",
            indicators={}, session={"label": session_label, "active": True},
            news={"blocked": True, "event": news_event, "minutes_away": minutes_away},
            risk={"allowed": None, "reason": None}, timestamp=timestamp,
        ))
        return

    # ── 3. Fetch market data ──────────────────────────────────────────────────
    print("Downloading market data...")
    data_1h, data_15m, data_5m, data_1m = fetch_live_data(include_m1=True)
    if data_1h.empty or data_15m.empty or data_5m.empty:
        print("Failed to fetch market data.")
        log_cycle(
            action="SKIPPED_NO_DATA",
            session=session_label, session_active=True,
            decision="Market data unavailable",
            rejection_reason="No market data from Yahoo Finance",
        )
        log_snapshot(build_snapshot(
            cycle="paper_trading", signal="NO TRADE", action="SKIPPED_NO_DATA",
            indicators={}, session={"label": session_label, "active": True},
            news={"blocked": False, "event": None, "minutes_away": None},
            risk={"allowed": None, "reason": None}, timestamp=timestamp,
        ))
        return

    # ── 4. Calculate indicators ───────────────────────────────────────────────
    ema50_1h   = current_ema(data_1h["Close"],  EMA_FAST)
    ema200_1h  = current_ema(data_1h["Close"],  EMA_SLOW)
    atr        = current_atr(data_1h)
    ema50_15m  = current_ema(data_15m["Close"], EMA_FAST)
    ema200_15m = current_ema(data_15m["Close"], EMA_SLOW)
    rsi_5m     = current_rsi(data_5m["Close"])
    price      = round(data_5m["Close"].iloc[-1], 2)

    print(f"Price: {price}  RSI(5M): {rsi_5m}  ATR: {atr}")
    bullish_1h  = ema50_1h  > ema200_1h
    bullish_15m = ema50_15m > ema200_15m

    _indicators_snap = {
        "price":             price,
        "rsi_5m":            rsi_5m,
        "ema50_1h":          ema50_1h,
        "ema200_1h":         ema200_1h,
        "ema50_15m":         ema50_15m,
        "ema200_15m":        ema200_15m,
        "atr":               atr,
        "trend_1h_bullish":  bullish_1h,
        "trend_15m_bullish": bullish_15m,
        "rsi_oversold":      rsi_5m < RSI_OVERSOLD,
        "rsi_overbought":    rsi_5m > RSI_OVERBOUGHT,
    }
    _session_snap = {"label": session_label, "active": True}
    _news_snap    = {"blocked": False, "event": None, "minutes_away": None}

    # Populate shared log kwargs with market data (enriched below)
    _log_kw.update(
        price=price, atr=atr, rsi_5m=rsi_5m,
        ema50_1h=ema50_1h, ema200_1h=ema200_1h,
        ema50_15m=ema50_15m, ema200_15m=ema200_15m,
        trend_1h="bullish" if bullish_1h else "bearish",
        trend_15m="bullish" if bullish_15m else "bearish",
        session=session_label, session_active=True,
        news_blocked=False,
    )

    # ── 5. Load all states ────────────────────────────────────────────────────
    state           = load_state()
    balance         = get_account_info().get("balance", PAPER_STARTING_BALANCE)
    risk_state      = load_risk_state(balance)
    strategy_state  = strategy_manager.load_state()
    cooldown_state  = cooldown_manager.load_state()
    engine          = AdaptiveEngine()
    print(f"Account balance: ${balance}  Open trades: {len(state['open_trades'])}")

    _log_kw["balance"] = balance
    _log_kw["daily_pnl"] = risk_state.get("daily_pnl", 0.0)
    _log_kw["trades_today"] = risk_state.get("trades_today", 0)
    _log_kw["consecutive_losses"] = risk_state.get("consecutive_losses", 0)

    # Load spread from advanced risk state
    try:
        from advanced_risk import load_state as _load_adv_state
        _adv = _load_adv_state()
        _spread_pts = _adv.get("last_spread")
        cooldown_manager.check_spread_cooldown(cooldown_state, spread_points=_spread_pts)
        _log_kw["spread_pts"] = _spread_pts
    except Exception:
        pass

    # ── 6. Update shadow outcomes (virtual trades) ────────────────────────────
    update_shadow_outcomes(price)

    # ── 7. Update open trades — may close some ────────────────────────────────
    check_open_trades(
        state, risk_state, price, timestamp,
        strategy_state=strategy_state,
        cooldown_state=cooldown_state,
    )

    # ── 8. Risk-engine protection check ──────────────────────────────────────
    allowed, reason = check_protection(risk_state)
    if not allowed:
        msg = (
            f"🛡 PROTECTION ACTIVE — No new trades\n\n"
            f"⚠️  Reason: {reason}\n"
            f"⏰ Time:   {timestamp}\n\n"
            f"{risk_block(risk_state)}"
        )
        print(msg)
        send_message(msg)
        log_risk_blocked(reason)
        log_cycle(
            action="SKIPPED_RISK",
            risk_allowed=False, risk_reason=reason,
            decision=f"Risk protection active — {reason}",
            rejection_reason=reason,
            **_log_kw,
        )
        log_snapshot(build_snapshot(
            cycle="paper_trading", signal="NO TRADE", action="SKIPPED_RISK",
            indicators=_indicators_snap, session=_session_snap, news=_news_snap,
            risk={"allowed": False, "reason": reason}, timestamp=timestamp,
        ))
        save_state(state)
        save_risk_state(risk_state)
        strategy_manager.save_state(strategy_state)
        cooldown_manager.save_state(cooldown_state)
        return

    # Detect regime
    regime_info   = detect_regime(data_1h)
    atr_ratio_val = regime_info.get("atr_ratio", 1.0)
    cooldown_manager.check_volatility_cooldown(cooldown_state, atr_ratio=atr_ratio_val)

    _log_kw.update(
        regime_info=regime_info,
        risk_allowed=True,
    )

    # ── 8b. Microstructure + Anti-Manipulation Engine ─────────────────────────
    _micro_result: dict = {}
    if _micro_ok and _micro_engine is not None:
        try:
            _micro_result = _micro_engine.analyze(
                price=price,
                atr=atr,
                data_5m=data_5m if not data_5m.empty else None,
                data_1h=data_1h if not data_1h.empty else None,
                session_label=session_label,
                spread_pts=_spread_pts,
                timestamp=timestamp,
            )
            _micro_score = _micro_result.get("env_score", 100)
            _micro_block = _micro_result.get("hard_block", False)
            _micro_mode  = _micro_result.get("safety_mode", {}).get("mode", "NORMAL")
            print(
                f"[Microstructure] Score={_micro_score:.0f} "
                f"Mode={_micro_mode} "
                f"{'BLOCKED — ' + _micro_result.get('block_reason','') if _micro_block else 'OK'}"
            )

            if _micro_block:
                _block_reason = _micro_result.get("block_reason", "Market conditions unsafe")
                msg = (
                    f"🛡 MICROSTRUCTURE BLOCK — No new trades\n\n"
                    f"📊 Market Quality: {_micro_score:.0f}/100\n"
                    f"⚠️  Reason: {_block_reason}\n"
                    f"⏰ Time:   {timestamp}\n\n"
                    f"{micro_telegram_block(_micro_result)}\n"
                    f"{risk_block(risk_state)}"
                )
                print(msg)
                send_message(msg)
                log_cycle(
                    action="SKIPPED_MICROSTRUCTURE",
                    risk_allowed=True, risk_reason=_block_reason,
                    decision=f"Microstructure block — {_block_reason}",
                    rejection_reason=_block_reason,
                    **_log_kw,
                )
                save_state(state)
                save_risk_state(risk_state)
                strategy_manager.save_state(strategy_state)
                cooldown_manager.save_state(cooldown_state)
                return
        except Exception as _me:
            print(f"[paper_trading] microstructure engine error (non-fatal): {_me}")

    # ── 9. Cooldown check ─────────────────────────────────────────────────────
    if cooldown_manager.is_in_cooldown(cooldown_state):
        status = cooldown_manager.get_status(cooldown_state)
        msg = (
            f"⏳ COOLDOWN ACTIVE — No new trades\n\n"
            f"📋 Reason:   {status['reason']}\n"
            f"⏳ Remaining: {status['minutes_remaining']:.0f} min\n"
            f"⏰ Resumes:  {status['expires_at']}\n\n"
            f"⏰ Time:     {timestamp}\n\n"
            f"{risk_block(risk_state)}"
        )
        print(msg)
        send_message(msg)
        log_cycle(
            action="SKIPPED_COOLDOWN",
            cooldown_active=True, cooldown_reason=status.get("reason"),
            decision=f"Cooldown: {status.get('reason')} — {status.get('minutes_remaining',0):.0f}min remaining",
            rejection_reason=f"Cooldown: {status.get('reason')}",
            **_log_kw,
        )
        log_snapshot(build_snapshot(
            cycle="paper_trading", signal="NO TRADE", action="SKIPPED_COOLDOWN",
            indicators=_indicators_snap, session=_session_snap, news=_news_snap,
            risk={"allowed": True, "reason": "cooldown_active"}, regime=regime_info,
            timestamp=timestamp,
        ))
        save_state(state)
        save_risk_state(risk_state)
        strategy_manager.save_state(strategy_state)
        cooldown_manager.save_state(cooldown_state)
        return

    # ── 10. Strategy selection ────────────────────────────────────────────────
    selection = strategy_manager.select_strategy(
        strategy_state,
        regime=regime_info.get("regime",     "Unknown"),
        volatility=regime_info.get("volatility", "Unknown"),
    )
    print(f"Active strategy: {selection['display_name'] or '⚠️ none'}  — {selection['reason']}")

    _log_kw.update(
        strategy=selection.get("name"),
        strategy_display=selection.get("display_name"),
        strategy_reason=selection.get("reason"),
    )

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

    _log_kw["signal"] = signal

    # ── 11. Signal entry filter ───────────────────────────────────────────────
    _filter_result = filter_signal(
        signal=signal,
        bullish_1h=bullish_1h,
        bullish_15m=bullish_15m,
        ema50_1h=ema50_1h,
        ema200_1h=ema200_1h,
        ema50_15m=ema50_15m,
        ema200_15m=ema200_15m,
        atr=atr,
        price=price,
        regime=regime_info.get("regime", "Unknown"),
        volatility=regime_info.get("volatility", "Normal"),
        atr_ratio=atr_ratio_val,
        session_label=session_label,
        strategy_name=selection.get("name"),
        data_m1=data_1m if not data_1m.empty else None,
        data_5m=data_5m,
    )

    _log_kw.update(
        signal_allowed=_filter_result.get("allowed"),
        signal_score=_filter_result.get("composite_score"),
        signal_block_reasons=_filter_result.get("block_reasons", []),
    )

    if signal != "NO TRADE" and not _filter_result["allowed"]:
        _block_summary = "; ".join(_filter_result["block_reasons"])
        print(f"🚦 Signal filter blocked {signal}: {_block_summary}")

        _fakeout_keywords = ("fake", "breakout", "fakeout")
        _fakeout_detected = any(
            any(kw in r.lower() for kw in _fakeout_keywords)
            for r in _filter_result.get("block_reasons", [])
        )
        cooldown_manager.check_fakeout_cooldown(cooldown_state, fakeout_detected=_fakeout_detected)

        log_signal_blocked(signal, _filter_result["block_reasons"],
                           _filter_result.get("composite_score", 0))
        # Shadow analysis — record what would have happened
        _stop, _tp_hyp = compute_sl_tp(signal, price, atr)
        log_shadow_decision(
            signal=signal, price=price, sl=_stop, tp=_tp_hyp,
            signal_score=_filter_result.get("composite_score"),
            exec_approved=False,
            exec_reason=f"Signal filter: {_block_summary[:80]}",
            strategy=selection.get("name"),
            regime=regime_info.get("regime"),
            volatility=regime_info.get("volatility"),
            session=session_label, atr=atr, rsi_5m=rsi_5m,
            spread_pts=_spread_pts, was_traded=False,
            rejection_reason=_block_summary,
        )

        log_cycle(
            action="SKIPPED_SIGNAL_FILTER",
            rejection_reason=_block_summary,
            decision=f"{signal} blocked by signal filter: {_block_summary}",
            **_log_kw,
        )
        _debug_snap = build_snapshot(
            cycle="paper_trading", signal=signal, action="SKIPPED_SIGNAL_FILTER",
            indicators=_indicators_snap, session=_session_snap, news=_news_snap,
            risk={"allowed": True, "reason": None}, regime=regime_info,
            timestamp=timestamp,
        )
        log_snapshot(_debug_snap)
        send_message(
            f"🚦 SIGNAL FILTER — Trade blocked\n\n"
            f"📊 Signal: {signal} XAUUSD\n"
            f"🎯 Filter score: {_filter_result['composite_score']}/100\n"
            f"⛔ Reason: {_block_summary}\n\n"
            f"⏰ {timestamp}  💰 {price}"
        )
        save_state(state)
        save_risk_state(risk_state)
        strategy_manager.save_state(strategy_state)
        cooldown_manager.save_state(cooldown_state)
        return

    already_open = any(t["signal"] == signal for t in state["open_trades"])

    # ── 12. Trade quality score ───────────────────────────────────────────────
    _score_result = score_trade_setup(
        signal=signal,
        bullish_1h=bullish_1h, bullish_15m=bullish_15m,
        rsi_5m=rsi_5m,
        regime=regime_info.get("regime", "Unknown"),
        volatility=regime_info.get("volatility", "Unknown"),
        trend_strength=regime_info.get("trend_strength", 0.0),
        consistency=regime_info.get("consistency", 0.0),
        atr_ratio=regime_info.get("atr_ratio", 1.0),
        session_label=session_label, session_active=True,
        news_blocked=False, minutes_to_news=minutes_away,
        risk_allowed=True,
    )
    print(f"Setup quality: {_score_result['score']}/100 ({_score_result['grade']})")

    _log_kw.update(
        setup_score=_score_result.get("score"),
        setup_grade=_score_result.get("grade"),
        setup_components=_score_result.get("components"),
    )

    # ── 13. Execution control ─────────────────────────────────────────────────
    _exec_decision = evaluate_execution(
        signal=signal,
        score=_score_result["score"],
        grade=_score_result["grade"],
        volatility=regime_info.get("volatility", "Normal"),
        regime=regime_info.get("regime",     "Unknown"),
        consecutive_losses=risk_state.get("consecutive_losses", 0),
    )
    print(f"Execution: {_exec_decision['priority']} Priority  "
          f"{'✅ Approved' if _exec_decision['approved'] else '🚫 Blocked'}"
          + (f"  — {_exec_decision['reason']}" if not _exec_decision["approved"] else ""))

    _log_kw.update(
        exec_approved=_exec_decision.get("approved"),
        exec_priority=_exec_decision.get("priority"),
        exec_reason=_exec_decision.get("reason"),
    )

    # ── 14. Adaptive Engine ───────────────────────────────────────────────────
    _safe_mode_active = False
    try:
        from advanced_risk import load_state as _load_adv_snap
        _adv_state_snap = _load_adv_snap()
        _safe_mode_active = bool(_adv_state_snap.get("safe_mode", False))
    except Exception:
        pass

    _adaptive_state = engine.evaluate(
        regime_info=regime_info,
        consecutive_losses=risk_state.get("consecutive_losses", 0),
        daily_pnl=risk_state.get("daily_pnl", 0.0),
        balance=balance,
        trade_score=_score_result["score"],
        atr=atr,
        price=price,
        safe_mode=_safe_mode_active,
    )
    _adaptive_mode = _adaptive_state.get("risk_mode", "NORMAL")
    print(
        f"Adaptive Engine: {_adaptive_mode}  "
        f"Lot×{_adaptive_state['lot_multiplier']:.2f}  "
        f"SL×{_adaptive_state['sl_multiplier']:.2f}  "
        f"TP×{_adaptive_state['tp_multiplier']:.2f}"
        + (f"  ⚠️ DANGEROUS" if _adaptive_state.get("dangerous") else "")
    )

    _log_kw.update(
        adaptive_mode=_adaptive_mode,
        lot_multiplier=_adaptive_state.get("lot_multiplier"),
        sl_multiplier=_adaptive_state.get("sl_multiplier"),
        tp_multiplier=_adaptive_state.get("tp_multiplier"),
        adaptive_dangerous=bool(_adaptive_state.get("dangerous")),
    )

    # ── 15. Local AI Engine ───────────────────────────────────────────────────
    _ai_engine = LocalAI()
    _ai_result = _ai_engine.evaluate(
        regime_info=regime_info,
        indicators=_indicators_snap,
        session_label=session_label,
        signal=signal,
        trade_score=_score_result["score"],
        consecutive_losses=risk_state.get("consecutive_losses", 0),
        atr=atr,
        price=price,
        spread_points=_spread_pts,
        closed_trades=state.get("closed_trades", []),
    )
    _ai_market  = _ai_result.get("market",       {})
    _ai_filter  = _ai_result.get("trade_filter", {})
    _ai_anomaly = _ai_result.get("anomaly",      {})
    print(
        f"AI Engine: {_ai_market.get('classification','?').upper()} "
        f"({_ai_market.get('confidence',0)}% conf)  "
        f"Prob: {_ai_filter.get('probability_score','?')}%  "
        + ("⚠️ ANOMALY " + _ai_anomaly.get("type","?")
           if _ai_anomaly.get("detected") else "✅ No anomalies")
    )

    # ── 15b. Smart Entry Confirmation Engine ──────────────────────────────────
    _eq_result: dict = {}
    if _eq_ok and _eq_engine is not None:
        try:
            _micro_details = _micro_result.get("details", {}) if _micro_result else {}
            _spread_baseline = (
                _micro_details.get("spread_anomaly", {}).get("baseline_pts")
                if _micro_details else None
            )
            _eq_result = _eq_engine.evaluate(
                signal=signal,
                price=price,
                atr=atr,
                rsi_5m=rsi_5m,
                bullish_1h=bullish_1h,
                bullish_15m=bullish_15m,
                ema50_1h=ema50_1h,
                ema200_1h=ema200_1h,
                atr_ratio=atr_ratio_val,
                volatility=regime_info.get("volatility", "Normal"),
                session_label=session_label,
                regime=regime_info.get("regime", "Unknown"),
                filter_result=_filter_result,
                setup_score=float(_score_result.get("score", 50)),
                exec_approved=_exec_decision.get("approved", True),
                adaptive_state=_adaptive_state,
                ai_result=_ai_result,
                micro_result=_micro_result if _micro_result else None,
                risk_state=risk_state,
                spread_pts=_spread_pts,
                spread_baseline=_spread_baseline,
                closed_trades=state.get("closed_trades", []),
                timestamp=timestamp,
            )
            _eq_score = _eq_result.get("score", 50)
            _eq_tier  = _eq_result.get("tier", "NORMAL")
            _eq_block = _eq_result.get("hard_block", False)
            print(
                f"EntryQuality: {_eq_tier} {_eq_score:.0f}/100 "
                f"{'🔴 BLOCKED' if _eq_block else ('🟢 HIGH CONF' if _eq_tier == 'HIGH_CONFIDENCE' else '🟡 Normal')}"
            )
            _log_kw.update(
                eq_score=_eq_score,
                eq_tier=_eq_tier,
                eq_block=_eq_block,
                eq_explanation=_eq_result.get("explanation"),
            )
            if _eq_block and signal != "NO TRADE":
                _eq_explanation = _eq_result.get("explanation", "Entry quality too low")
                print(f"🔴 Entry Quality Engine — trade blocked: {_eq_explanation}")
                log_cycle(
                    action="SKIPPED_ENTRY_QUALITY",
                    rejection_reason=_eq_explanation,
                    decision=f"Entry quality engine blocked {signal}: {_eq_explanation}",
                    **_log_kw,
                )
                log_shadow_decision(
                    signal=signal, price=price,
                    sl=compute_sl_tp(signal, price, atr)[0],
                    tp=compute_sl_tp(signal, price, atr)[1],
                    setup_score=_score_result.get("score"),
                    signal_score=_filter_result.get("composite_score"),
                    exec_approved=False,
                    exec_reason=f"EntryQuality blocked: {_eq_explanation}",
                    strategy=selection.get("name"),
                    regime=regime_info.get("regime"),
                    volatility=regime_info.get("volatility"),
                    session=session_label, atr=atr, rsi_5m=rsi_5m,
                    spread_pts=_spread_pts, was_traded=False,
                    rejection_reason=_eq_explanation,
                )
                send_message(
                    f"🔴 ENTRY QUALITY — Trade blocked\n\n"
                    f"📊 Signal: {signal} XAUUSD\n"
                    f"🎯 Quality score: {_eq_score:.0f}/100\n"
                    f"⛔ {_eq_explanation}\n\n"
                    f"{eq_telegram_block(_eq_result)}\n"
                    f"⏰ {timestamp}  💰 {price}"
                )
                save_state(state)
                save_risk_state(risk_state)
                strategy_manager.save_state(strategy_state)
                cooldown_manager.save_state(cooldown_state)
                return
        except Exception as _eq_err:
            print(f"[paper_trading] entry_quality step error (non-fatal): {_eq_err}")

    # ── 15c. Live Execution Intelligence Engine ───────────────────────────────
    _ei_result: dict = {}
    _ei_ok = True
    try:
        from execution_intelligence import assess as _ei_assess
    except ImportError:
        _ei_ok = False

    if _ei_ok:
        try:
            # Recover last-cycle timestamp for latency estimate
            _lc_ts: str | None = None
            _last_price: float | None = None
            try:
                import json as _json_lc
                with open(os.path.join("trades", "last_cycle.json")) as _lc_f:
                    _lc_data = _json_lc.load(_lc_f)
                    _lc_ts = _lc_data.get("timestamp_utc") or _lc_data.get("timestamp")
                    _last_price = _lc_data.get("prev_price") or _lc_data.get("price")
            except Exception:
                pass

            _spread_baseline: float | None = None
            try:
                _spread_baseline = (
                    _micro_result.get("details", {}).get("spread_anomaly", {}).get("baseline_pts")
                    if _micro_result else None
                )
            except Exception:
                pass

            _ei_result = _ei_assess(
                signal=signal,
                price=price,
                atr=atr,
                spread_pts=_spread_pts,
                spread_baseline=_spread_baseline,
                session=session_label,
                regime=regime_info.get("regime", "Unknown"),
                volatility=regime_info.get("volatility", "Normal"),
                rsi_5m=rsi_5m,
                atr_ratio=atr_ratio_val,
                timestamp=timestamp,
                risk_state=risk_state,
                adaptive_state=_adaptive_state,
                ai_result=_ai_result,
                last_cycle_ts=_lc_ts,
                last_price=_last_price,
            )
            _ei_decision = _ei_result.get("decision", "EXECUTE")
            _ei_score    = _ei_result.get("execution_score", 100)
            _ei_grade    = _ei_result.get("score_grade", "UNKNOWN")
            _ei_protect  = _ei_result.get("protect_mode_active", False)
            print(
                f"[ExecIntel] Score={_ei_score}/100 Grade={_ei_grade} "
                f"Decision={_ei_decision}"
                + (f" 🛡 PROTECT: {_ei_result.get('protect_mode_reason','')}" if _ei_protect else "")
            )
        except Exception as _ei_err:
            print(f"[paper_trading] execution_intelligence step error (non-fatal): {_ei_err}")
            _ei_result = {}

    # ── 15c-gate. Execution Intelligence decision pre-check ───────────────────
    _ei_decision  = _ei_result.get("decision", "EXECUTE") if _ei_result else "EXECUTE"
    _ei_score_val = _ei_result.get("execution_score", 100) if _ei_result else 100
    _ei_lot_factor = float(_ei_result.get("lot_factor", 1.0)) if _ei_result else 1.0

    if signal != "NO TRADE" and _ei_result and _ei_decision in ("CANCEL", "PROTECT_MODE", "WAIT"):
        _ei_block_reason = _ei_result.get("decision_reason", f"Execution Intelligence: {_ei_decision}")
        _ei_action_log = {
            "CANCEL":       "SKIPPED_EI_CANCEL",
            "PROTECT_MODE": "SKIPPED_EI_PROTECT",
            "WAIT":         "SKIPPED_EI_WAIT",
        }.get(_ei_decision, "SKIPPED_EI")
        _ei_emoji = {"CANCEL": "🚫", "PROTECT_MODE": "🛡", "WAIT": "⏳"}.get(_ei_decision, "⛔")
        print(f"{_ei_emoji} ExecIntel {_ei_decision} — {_ei_block_reason}")
        log_cycle(
            action=_ei_action_log,
            rejection_reason=_ei_block_reason,
            decision=f"Execution Intelligence {_ei_decision} ({_ei_score_val}/100): {_ei_block_reason}",
            **_log_kw,
        )
        send_message(
            f"{_ei_emoji} EXECUTION INTELLIGENCE — Trade {_ei_decision}\n\n"
            f"📊 Signal:  {signal} XAUUSD\n"
            f"🎯 EQ Score: {_ei_score_val}/100\n"
            f"⛔ Reason:  {_ei_block_reason}\n\n"
            f"⏰ {timestamp}  💰 {price}"
        )
        save_state(state)
        save_risk_state(risk_state)
        strategy_manager.save_state(strategy_state)
        cooldown_manager.save_state(cooldown_state)
        return

    # ── 16. Trade execution branch ────────────────────────────────────────────
    if signal != "NO TRADE" and not already_open and _exec_decision["approved"]:

        # Adaptive skip gate
        _adaptive_skip, _adaptive_skip_reason = engine.should_skip_trade(_adaptive_state)
        if _adaptive_skip:
            print(f"🔴 Adaptive Engine blocked trade: {_adaptive_skip_reason}")
            record_decision(_exec_decision)
            log_shadow_decision(
                signal=signal, price=price,
                sl=compute_sl_tp(signal, price, atr)[0],
                tp=compute_sl_tp(signal, price, atr)[1],
                setup_score=_score_result.get("score"),
                signal_score=_filter_result.get("composite_score"),
                exec_approved=False,
                exec_reason=f"Adaptive blocked: {_adaptive_skip_reason}",
                strategy=selection.get("name"),
                regime=regime_info.get("regime"),
                volatility=regime_info.get("volatility"),
                session=session_label, atr=atr, rsi_5m=rsi_5m,
                spread_pts=_spread_pts, adaptive_mode=_adaptive_mode,
                was_traded=False, rejection_reason=_adaptive_skip_reason,
            )
            log_cycle(
                action="SKIPPED_ADAPTIVE",
                rejection_reason=_adaptive_skip_reason,
                decision=f"Adaptive engine blocked: {_adaptive_skip_reason}",
                **_log_kw,
            )
            send_message(
                f"🔴 ADAPTIVE ENGINE — Trade blocked\n\n"
                f"📊 Signal:    {signal} XAUUSD\n"
                f"🛡  Mode:     {_adaptive_mode}\n"
                f"⛔ Reason:    {_adaptive_skip_reason}\n\n"
                f"⏰ {timestamp}  💰 {price}\n\n"
                f"{adaptive_block(_adaptive_state)}"
            )
            save_state(state)
            save_risk_state(risk_state)
            strategy_manager.save_state(strategy_state)
            cooldown_manager.save_state(cooldown_state)
            return

        # Compute SL/TP with adaptive multipliers
        stop_loss, take_profit = compute_sl_tp(
            signal, price, atr,
            sl_multiplier=_adaptive_state.get("sl_multiplier"),
            tp_multiplier=_adaptive_state.get("tp_multiplier"),
        )
        lot_info = calculate_lot_size(balance, price, stop_loss)
        _base_lot = lot_info["lot"]
        _adapted_lot = engine.apply_lot_multiplier(_base_lot, _adaptive_state)
        if _adapted_lot != _base_lot:
            print(f"  Lot adjusted: {_base_lot} → {_adapted_lot} (×{_adaptive_state['lot_multiplier']:.2f})")
        lot_info = {**lot_info, "lot": _adapted_lot}

        # ── Execution Intelligence lot reduction ────────────────────────────
        if _ei_decision == "REDUCE_LOT" and _ei_lot_factor < 1.0 and _adapted_lot > 0:
            _ei_reduced_lot = round(_adapted_lot * _ei_lot_factor, 2)
            _ei_reduced_lot = max(_ei_reduced_lot, 0.01)
            print(f"  [ExecIntel] REDUCE_LOT: {_adapted_lot} → {_ei_reduced_lot} (×{_ei_lot_factor:.2f})")
            _adapted_lot = _ei_reduced_lot
            lot_info = {**lot_info, "lot": _adapted_lot}

        # ── Order validation (belt-and-suspenders) ─────────────────────────
        _val_result = validate_order(
            signal=signal,
            price=price,
            sl=stop_loss,
            tp=take_profit,
            lot=_adapted_lot,
            open_trades=state["open_trades"],
            risk_state=risk_state,
            cooldown_state=cooldown_state,
            spread_pts=_spread_pts,
            balance=balance,
            atr=atr,
            session_active=session_active,
        )

        _sl_pts = abs(price - stop_loss)
        _tp_pts = abs(price - take_profit)
        _rr     = round(_tp_pts / _sl_pts, 2) if _sl_pts > 0 else None

        _log_kw.update(
            sl=stop_loss, tp=take_profit,
            sl_pts=round(_sl_pts, 2),
            tp_pts=round(_tp_pts, 2),
            rr_ratio=_rr,
            lot_size=_adapted_lot,
            risk_usd=lot_info.get("risk_amount"),
            order_valid=_val_result.allowed,
            order_rejection_reasons=_val_result.reasons,
        )

        if not _val_result.allowed:
            _rej_summary = format_rejection_summary(_val_result)
            print(f"🚫 Order validation failed: {_rej_summary}")
            from event_logger import log_order_validation_failed
            log_order_validation_failed(signal, _val_result.reasons)
            log_cycle(
                action="SKIPPED_ORDER_VALIDATION",
                rejection_reason=_rej_summary,
                decision=f"Order validation failed: {_rej_summary}",
                **_log_kw,
            )
            send_message(
                f"🚫 ORDER VALIDATION FAILED\n\n"
                f"📊 Signal: {signal} XAUUSD\n"
                f"⛔ Reasons:\n" + "\n".join(f"  • {r}" for r in _val_result.reasons) +
                f"\n\n⏰ {timestamp}  💰 {price}"
            )
            save_state(state)
            save_risk_state(risk_state)
            strategy_manager.save_state(strategy_state)
            cooldown_manager.save_state(cooldown_state)
            return

        if _val_result.warnings:
            print(f"⚠️  Order warnings: {'; '.join(_val_result.warnings)}")

        # All checks passed — open trade or send signal (SIGNALS_ONLY mode)
        from config import SIGNALS_ONLY as _SIGNALS_ONLY
        log_shadow_decision(
            signal=signal, price=price, sl=stop_loss, tp=take_profit,
            setup_score=_score_result.get("score"),
            signal_score=_filter_result.get("composite_score"),
            exec_approved=True, exec_reason="All checks passed",
            strategy=selection.get("name"),
            regime=regime_info.get("regime"),
            volatility=regime_info.get("volatility"),
            session=session_label, atr=atr, rsi_5m=rsi_5m,
            spread_pts=_spread_pts, adaptive_mode=_adaptive_mode,
            was_traded=not _SIGNALS_ONLY,
        )
        _debug_snap = build_snapshot(
            cycle="paper_trading", signal=signal,
            action="SIGNAL_SENT" if _SIGNALS_ONLY else "TRADE_OPENED",
            indicators=_indicators_snap, session=_session_snap, news=_news_snap,
            risk={"allowed": True, "reason": None}, regime=regime_info,
            stop_loss=stop_loss, take_profit=take_profit, timestamp=timestamp,
            score=_score_result,
        )
        log_snapshot(_debug_snap)
        record_decision(_exec_decision)

        if _SIGNALS_ONLY:
            # ── SIGNALS_ONLY mode: send Telegram signal, skip trade execution ──
            try:
                from signal_notifier import send_signal_notification
                send_signal_notification(
                    signal=signal,
                    price=price,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    lot_info=lot_info,
                    score_result=_score_result,
                    eq_result=_eq_result if _eq_result else {},
                    ai_result=_ai_result,
                    adaptive_state=_adaptive_state,
                    selection=selection,
                    session=session_label,
                    regime_info=regime_info,
                    atr=atr,
                    rsi_5m=rsi_5m,
                    risk_state=risk_state,
                    balance=balance,
                    timestamp=timestamp,
                )
            except Exception as _sn_err:
                print(f"[paper_trading] signal_notifier error: {_sn_err}")
            log_cycle(
                action="SIGNAL_SENT",
                decision=f"SIGNALS_ONLY: {signal} signal @ {price}  SL={stop_loss}  TP={take_profit}",
                **_log_kw,
            )
        else:
            # ── Normal trading mode: open the paper trade ─────────────────────
            strategy_manager.record_trade_opened(strategy_state, selection["name"])
            open_new_trade(
                state, risk_state, lot_info,
                signal, price, stop_loss, take_profit, session_label, timestamp,
                regime_info=regime_info,
                score_result=_score_result,
                exec_decision=_exec_decision,
                selection=selection,
            )
            cooldown_manager.record_trade_opened(cooldown_state, timestamp)
            cooldown_manager.check_frequency_cooldown(cooldown_state)
            log_cycle(
                action="TRADE_OPENED",
                decision=f"{signal} #{len(state['open_trades'])} opened @ {price}  SL={stop_loss}  TP={take_profit}",
                **_log_kw,
            )

    elif signal != "NO TRADE" and not already_open and not _exec_decision["approved"]:
        _rej = _exec_decision.get("reason", "Execution controller blocked")
        _debug_snap = build_snapshot(
            cycle="paper_trading", signal=signal, action="SKIPPED_EXECUTION",
            indicators=_indicators_snap, session=_session_snap, news=_news_snap,
            risk={"allowed": True, "reason": None}, regime=regime_info,
            timestamp=timestamp, score=_score_result,
        )
        log_snapshot(_debug_snap)
        record_decision(_exec_decision)

        # Shadow analysis — record blocked trade with its hypothetical geometry
        _stop, _tp_hyp = compute_sl_tp(
            signal, price, atr,
            sl_multiplier=_adaptive_state.get("sl_multiplier"),
            tp_multiplier=_adaptive_state.get("tp_multiplier"),
        )
        log_shadow_decision(
            signal=signal, price=price, sl=_stop, tp=_tp_hyp,
            setup_score=_score_result.get("score"),
            signal_score=_filter_result.get("composite_score"),
            exec_approved=False, exec_reason=_rej,
            strategy=selection.get("name"),
            regime=regime_info.get("regime"),
            volatility=regime_info.get("volatility"),
            session=session_label, atr=atr, rsi_5m=rsi_5m,
            spread_pts=_spread_pts, adaptive_mode=_adaptive_mode,
            was_traded=False, rejection_reason=_rej,
        )
        log_cycle(
            action="SKIPPED_EXECUTION",
            sl=_stop, tp=_tp_hyp,
            rejection_reason=_rej,
            decision=f"{signal} blocked by execution control: {_rej}",
            **_log_kw,
        )

        total_closed = state["wins"] + state["losses"]
        win_rate     = round(state["wins"] / total_closed * 100, 1) if total_closed else 0
        pnl_icon     = "🟢" if state["total_pnl_usd"] >= 0 else "🔴"
        direction_icon = "🟢" if signal == "BUY" else "🔴"

        send_message(
            f"🚫 TRADE BLOCKED — Execution Control\n\n"
            f"{direction_icon} Signal:    {signal} XAUUSD\n"
            f"{exec_telegram_line(_exec_decision)}\n\n"
            f"🕐 Session:  {session_label}\n"
            f"⏰ Time:     {timestamp}\n"
            f"💰 Price:    {price}\n\n"
            f"{risk_block(risk_state)}\n\n"
            f"── Running Statistics ──\n"
            f"📂 Open Trades:   {len(state['open_trades'])}\n"
            f"📈 Closed Trades: {total_closed}\n"
            f"✅ Wins:          {state['wins']}\n"
            f"❌ Losses:        {state['losses']}\n"
            f"🎯 Win Rate:      {win_rate}%\n"
            f"{pnl_icon} Total P&L:    ${state['total_pnl_usd']}"
        )

    else:
        _pt_action = "SKIPPED_DUPLICATE" if signal != "NO TRADE" else "SKIPPED_NO_SIGNAL"
        _debug_snap = build_snapshot(
            cycle="paper_trading", signal=signal, action=_pt_action,
            indicators=_indicators_snap, session=_session_snap, news=_news_snap,
            risk={"allowed": True, "reason": None}, regime=regime_info,
            timestamp=timestamp, score=_score_result,
        )
        log_snapshot(_debug_snap)

        # Shadow analysis even for NO TRADE cycles
        log_shadow_decision(
            signal=signal, price=price, sl=None, tp=None,
            setup_score=_score_result.get("score"),
            signal_score=_filter_result.get("composite_score"),
            exec_approved=None, exec_reason="No signal",
            strategy=selection.get("name"),
            regime=regime_info.get("regime"),
            volatility=regime_info.get("volatility"),
            session=session_label, atr=atr, rsi_5m=rsi_5m,
            spread_pts=_spread_pts, adaptive_mode=_adaptive_mode,
            was_traded=False,
            rejection_reason="Duplicate position" if _pt_action == "SKIPPED_DUPLICATE" else None,
        )
        log_cycle(
            action=_pt_action,
            decision="Duplicate position already open" if _pt_action == "SKIPPED_DUPLICATE" else "No signal this cycle",
            rejection_reason="Duplicate position" if _pt_action == "SKIPPED_DUPLICATE" else None,
            **_log_kw,
        )

        print("No valid trade setup at this time.")
        total_closed = state["wins"] + state["losses"]
        win_rate     = round(state["wins"] / total_closed * 100, 1) if total_closed else 0
        pnl_icon     = "🟢" if state["total_pnl_usd"] >= 0 else "🔴"

        _debug_block   = build_telegram_debug_block(_debug_snap)
        _debug_section = f"\n\n{_debug_block}" if _debug_block else ""

        send_message(
            f"⏸ No valid trade setup\n\n"
            f"🕐 Session: {session_label}\n"
            f"⏰ Time:    {timestamp}\n"
            f"💰 Price:   {price}\n"
            f"📊 RSI(5M): {rsi_5m}\n\n"
            f"{risk_block(risk_state)}\n\n"
            f"── Running Statistics ──\n"
            f"📂 Open Trades:   {len(state['open_trades'])}\n"
            f"📈 Closed Trades: {total_closed}\n"
            f"✅ Wins:          {state['wins']}\n"
            f"❌ Losses:        {state['losses']}\n"
            f"🎯 Win Rate:      {win_rate}%\n"
            f"{pnl_icon} Total P&L:    ${state['total_pnl_usd']}"
            f"{_debug_section}"
        )

    # ── 17. Persist everything ────────────────────────────────────────────────
    save_state(state)
    save_risk_state(risk_state)
    strategy_manager.save_state(strategy_state)
    cooldown_manager.save_state(cooldown_state)
    print(f"State saved to {PAPER_TRADES_FILE}")

    # ── 18. Smart Trade Management Engine ────────────────────────────────────
    # Runs after state is saved so it reads the freshly persisted open trades,
    # applies dynamic SL/TP/BE/trailing adjustments, and writes updated values
    # back to paper_trades.json for the next cycle to consume.
    try:
        from smart_trade_manager import run_cycle as _sm_run_cycle
        _sm_run_cycle()
    except Exception as _sm_e:
        print(f"[paper_trading] smart_trade_manager error: {_sm_e}")


if __name__ == "__main__":
    main()
