"""
signal_store.py
───────────────
Persistent signal log for SIGNALS_ONLY mode.

Each signal that passes all filters and would have been traded is recorded
here with full metadata.  The store also tracks outcome (TP/SL hit) by
comparing the signal's levels against the live price each cycle.

State file: trades/signals_log.json

Schema
──────
{
  "signals": [
    {
      "id":           int,
      "timestamp":    str,   ISO UTC
      "symbol":       "XAUUSD",
      "direction":    "BUY"|"SELL",
      "entry_price":  float,
      "stop_loss":    float,
      "take_profit":  float,
      "sl_pts":       float,
      "tp_pts":       float,
      "rr_ratio":     float,
      "atr":          float,
      "lot":          float,
      "confidence":   float,   0-100 composite
      "quality":      str,     LOW|MEDIUM|HIGH|EXTREME
      "score":        float,   setup score 0-100
      "eq_score":     float|null,
      "strategy":     str,
      "session":      str,
      "regime":       str,
      "volatility":   str,
      "reasons":      [str],
      "status":       "active"|"hit_tp"|"hit_sl"|"expired",
      "outcome_price": float|null,
      "outcome_at":   str|null,
      "sent":         bool    was it sent to Telegram?
    }, ...
  ],
  "stats": {
    "total_analyzed":   int,
    "total_sent":       int,
    "total_active":     int,
    "total_hit_tp":     int,
    "total_hit_sl":     int,
    "total_expired":    int,
    "winrate":          float|null,
    "avg_confidence":   float|null,
    "last_signal_at":   str|null
  }
}

Usage
─────
    from signal_store import (
        log_signal, update_outcomes,
        get_stats, get_active_signals, get_recent_signals,
    )
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from config import TRADES_DIR

SIGNALS_LOG_FILE = os.path.join(TRADES_DIR, "signals_log.json")

# Signals expire after this many cycles if TP/SL not hit
_SIGNAL_EXPIRY_CYCLES = 20   # ≈ 100 min at 5-min cycles


# ── IO helpers ────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _atomic_write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def _empty_store() -> dict[str, Any]:
    return {
        "signals": [],
        "stats": {
            "total_analyzed":  0,
            "total_sent":      0,
            "total_active":    0,
            "total_hit_tp":    0,
            "total_hit_sl":    0,
            "total_expired":   0,
            "winrate":         None,
            "avg_confidence":  None,
            "last_signal_at":  None,
        },
    }


def load_store() -> dict[str, Any]:
    """Load signal store from disk.  Returns empty store on error."""
    try:
        with open(SIGNALS_LOG_FILE) as fh:
            data = json.load(fh)
        data.setdefault("signals", [])
        data.setdefault("stats", _empty_store()["stats"])
        return data
    except Exception:
        return _empty_store()


def save_store(store: dict[str, Any]) -> None:
    """Atomic write of signal store."""
    _atomic_write(SIGNALS_LOG_FILE, store)


# ── Signal quality grading ────────────────────────────────────────────────────

QUALITY_TIERS = {
    "EXTREME": {"min": 85, "icon": "🔥", "label": "EXTREME"},
    "HIGH":    {"min": 70, "icon": "⭐", "label": "HIGH"},
    "MEDIUM":  {"min": 50, "icon": "🟡", "label": "MEDIUM"},
    "LOW":     {"min":  0, "icon": "⚪", "label": "LOW"},
}


def compute_confidence(
    score:    float,
    eq_score: float | None = None,
    ai_conf:  float | None = None,
) -> float:
    """
    Compute composite signal confidence (0-100).

    Weights:
      60% setup score (from trade_score.py)
      25% entry quality score (if available)
      15% AI classification confidence (if available)
    """
    weight_score = 0.60
    weight_eq    = 0.25
    weight_ai    = 0.15

    if eq_score is None and ai_conf is None:
        return round(float(score), 1)

    if eq_score is None:
        weight_score += weight_eq
        weight_eq     = 0.0
    if ai_conf is None:
        weight_score += weight_ai
        weight_ai     = 0.0

    conf = (
        float(score)    * weight_score +
        float(eq_score  if eq_score  is not None else 0) * weight_eq +
        float(ai_conf   if ai_conf   is not None else 0) * weight_ai
    )
    return round(min(100.0, max(0.0, conf)), 1)


def grade_confidence(confidence: float) -> str:
    """Return quality tier name for a given confidence score."""
    for tier, info in QUALITY_TIERS.items():
        if confidence >= info["min"]:
            return tier
    return "LOW"


# ── Core operations ───────────────────────────────────────────────────────────

def log_signal(
    direction:   str,
    entry_price: float,
    stop_loss:   float,
    take_profit: float,
    atr:         float,
    lot:         float,
    score:       float,
    confidence:  float,
    quality:     str,
    strategy:    str | None    = None,
    session:     str           = "Unknown",
    regime:      str           = "Unknown",
    volatility:  str           = "Unknown",
    eq_score:    float | None  = None,
    reasons:     list[str]     = [],
    sent:        bool          = True,
    timestamp:   str | None    = None,
) -> dict[str, Any]:
    """
    Record a signal in the store.  Returns the created signal dict.
    Thread-safe: file write is atomic.
    """
    store = load_store()
    sid   = len(store["signals"]) + 1
    ts    = timestamp or _now()

    sl_pts = round(abs(entry_price - stop_loss),   2)
    tp_pts = round(abs(entry_price - take_profit), 2)
    rr     = round(tp_pts / sl_pts, 2) if sl_pts > 0 else None

    signal: dict[str, Any] = {
        "id":           sid,
        "timestamp":    ts,
        "symbol":       "XAUUSD",
        "direction":    direction,
        "entry_price":  round(entry_price, 2),
        "stop_loss":    round(stop_loss,   2),
        "take_profit":  round(take_profit, 2),
        "sl_pts":       sl_pts,
        "tp_pts":       tp_pts,
        "rr_ratio":     rr,
        "atr":          round(atr, 2),
        "lot":          lot,
        "confidence":   confidence,
        "quality":      quality,
        "score":        round(score, 1),
        "eq_score":     round(eq_score, 1) if eq_score is not None else None,
        "strategy":     strategy,
        "session":      session,
        "regime":       regime,
        "volatility":   volatility,
        "reasons":      list(reasons),
        "status":       "active",
        "outcome_price": None,
        "outcome_at":   None,
        "cycles_open":  0,
        "sent":         sent,
    }

    store["signals"].append(signal)
    _recompute_stats(store)
    save_store(store)
    return signal


def update_outcomes(current_price: float) -> list[str]:
    """
    Check active signals against current price.
    Update status to "hit_tp", "hit_sl", or "expired".
    Returns list of outcome messages.
    Call once per trading cycle.
    """
    store    = load_store()
    outcomes = []
    now_str  = _now()

    for sig in store["signals"]:
        if sig["status"] != "active":
            continue

        direction = sig["direction"]
        entry     = sig["entry_price"]
        sl        = sig["stop_loss"]
        tp        = sig["take_profit"]
        cycles    = sig.get("cycles_open", 0) + 1
        sig["cycles_open"] = cycles

        hit_tp = hit_sl = False
        if direction == "BUY":
            hit_tp = current_price >= tp
            hit_sl = current_price <= sl
        elif direction == "SELL":
            hit_tp = current_price <= tp
            hit_sl = current_price >= sl

        if hit_tp:
            sig["status"]       = "hit_tp"
            sig["outcome_price"] = current_price
            sig["outcome_at"]   = now_str
            pnl = round((tp - entry if direction == "BUY" else entry - tp) * sig["lot"] * 100, 2)
            outcomes.append(
                f"✅ Signal #{sig['id']} {direction} hit TP @ {current_price}  +${pnl}"
            )
        elif hit_sl:
            sig["status"]       = "hit_sl"
            sig["outcome_price"] = current_price
            sig["outcome_at"]   = now_str
            loss = round((entry - sl if direction == "BUY" else sl - entry) * sig["lot"] * 100, 2)
            outcomes.append(
                f"❌ Signal #{sig['id']} {direction} hit SL @ {current_price}  -${loss}"
            )
        elif cycles >= _SIGNAL_EXPIRY_CYCLES:
            sig["status"]       = "expired"
            sig["outcome_price"] = current_price
            sig["outcome_at"]   = now_str
            outcomes.append(
                f"⏰ Signal #{sig['id']} {direction} expired after {cycles} cycles"
            )

    if outcomes:
        _recompute_stats(store)
        save_store(store)

    return outcomes


def _recompute_stats(store: dict[str, Any]) -> None:
    """Recompute stats from signals list in-place."""
    sigs     = store["signals"]
    sent     = [s for s in sigs if s.get("sent")]
    active   = [s for s in sent if s["status"] == "active"]
    hit_tp   = [s for s in sent if s["status"] == "hit_tp"]
    hit_sl   = [s for s in sent if s["status"] == "hit_sl"]
    expired  = [s for s in sent if s["status"] == "expired"]
    resolved = hit_tp + hit_sl

    winrate: float | None = None
    if resolved:
        winrate = round(len(hit_tp) / len(resolved) * 100, 1)

    avg_conf: float | None = None
    if sent:
        avg_conf = round(sum(s["confidence"] for s in sent) / len(sent), 1)

    last_at: str | None = sent[-1]["timestamp"] if sent else None

    store["stats"] = {
        "total_analyzed":  len(sigs),
        "total_sent":      len(sent),
        "total_active":    len(active),
        "total_hit_tp":    len(hit_tp),
        "total_hit_sl":    len(hit_sl),
        "total_expired":   len(expired),
        "winrate":         winrate,
        "avg_confidence":  avg_conf,
        "last_signal_at":  last_at,
    }


# ── Read helpers ──────────────────────────────────────────────────────────────

def get_stats() -> dict[str, Any]:
    return load_store()["stats"]


def get_active_signals() -> list[dict[str, Any]]:
    return [s for s in load_store()["signals"] if s["status"] == "active"]


def get_recent_signals(n: int = 10) -> list[dict[str, Any]]:
    """Return the N most-recent sent signals (newest first)."""
    sent = [s for s in load_store()["signals"] if s.get("sent")]
    return list(reversed(sent[-n:]))
