"""
user_profile.py
───────────────
User preference store for the Telegram Institutional Signal Assistant.

Persists to trades/user_profile.json and provides personalized risk
calculations on demand.  All reads/writes are atomic (write-then-rename).

Profile fields:
  capital        float  — user-declared account size in USD
  risk_profile   str    — "conservative" | "moderate" | "aggressive"
  chat_id        str    — Telegram chat ID (auto-populated on first command)
  created_at     str    — ISO UTC timestamp of first save
  updated_at     str    — ISO UTC timestamp of last update

Risk presets (risk per trade as % of capital):
  conservative   0.5 %  — capital-preservation focus
  moderate       1.0 %  — balanced   (default)
  aggressive     2.0 %  — growth focus

Usage:
    from user_profile import load_profile, update_capital, get_personalized_sizing
    profile = load_profile()
    profile = update_capital(5000.0)
    sizing  = get_personalized_sizing(price=3350.0, sl_distance=18.5)
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from typing import Any

from config import TRADES_DIR, PIP_VALUE_PER_LOT, LOT_STEP, MIN_LOT, MAX_LOT

USER_PROFILE_FILE = os.path.join(TRADES_DIR, "user_profile.json")

# ── Risk presets ──────────────────────────────────────────────────────────────

RISK_PRESETS: dict[str, dict[str, Any]] = {
    "conservative": {
        "risk_pct":    0.5,
        "label":       "Conservative",
        "description": "0.5% per trade — capital preservation focus",
        "icon":        "🛡",
    },
    "moderate": {
        "risk_pct":    1.0,
        "label":       "Moderate",
        "description": "1.0% per trade — balanced risk/reward",
        "icon":        "⚖️",
    },
    "aggressive": {
        "risk_pct":    2.0,
        "label":       "Aggressive",
        "description": "2.0% per trade — maximum growth focus",
        "icon":        "🚀",
    },
}

DEFAULT_PROFILE: dict[str, Any] = {
    "capital":      10_000.0,
    "risk_profile": "moderate",
    "chat_id":      None,
    "created_at":   None,
    "updated_at":   None,
}


# ── IO helpers ────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _atomic_write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


# ── Public profile API ────────────────────────────────────────────────────────

def load_profile() -> dict[str, Any]:
    """
    Load user profile from disk.
    Returns a fully-populated dict (missing keys filled from defaults).
    Never raises — returns defaults if file is missing or corrupt.
    """
    try:
        with open(USER_PROFILE_FILE) as fh:
            data = json.load(fh)
        for k, v in DEFAULT_PROFILE.items():
            data.setdefault(k, v)
        return data
    except Exception:
        return dict(DEFAULT_PROFILE)


def save_profile(profile: dict[str, Any]) -> None:
    """Atomic write of profile to disk."""
    _atomic_write(USER_PROFILE_FILE, profile)


def update_capital(amount: float) -> dict[str, Any]:
    """Set capital and persist.  Returns the updated profile."""
    profile = load_profile()
    profile["capital"]    = round(float(amount), 2)
    profile["updated_at"] = _now()
    profile.setdefault("created_at", _now())
    save_profile(profile)
    return profile


def update_risk_profile(level: str) -> dict[str, Any] | None:
    """
    Set risk profile level.
    Returns the updated profile, or None if level is not recognised.
    """
    if level not in RISK_PRESETS:
        return None
    profile = load_profile()
    profile["risk_profile"] = level
    profile["updated_at"]   = _now()
    profile.setdefault("created_at", _now())
    save_profile(profile)
    return profile


def register_chat_id(chat_id: str) -> None:
    """Store the user's Telegram chat_id on first interaction."""
    cid = str(chat_id)
    profile = load_profile()
    if profile.get("chat_id") != cid:
        profile["chat_id"] = cid
        profile["updated_at"] = _now()
        profile.setdefault("created_at", _now())
        save_profile(profile)


# ── Calculations ──────────────────────────────────────────────────────────────

def compute_suggested_lot(
    capital:           float,
    risk_pct:          float,
    sl_distance:       float,
    pip_value_per_lot: float = PIP_VALUE_PER_LOT,
    lot_step:          float = LOT_STEP,
    min_lot:           float = MIN_LOT,
    max_lot:           float = MAX_LOT,
) -> float:
    """
    Suggested lot size from capital, risk %, and stop-loss distance.

    Formula:
        lot = (capital × risk_pct/100) / (sl_distance × pip_value_per_lot)

    sl_distance      — price units (e.g. $15.00 for XAUUSD)
    pip_value_per_lot — $100 / lot for XAUUSD ($1 move × 1 lot = $100 P&L)
    """
    if sl_distance <= 0 or pip_value_per_lot <= 0:
        return min_lot
    risk_amount = capital * (risk_pct / 100.0)
    raw_lot     = risk_amount / (sl_distance * pip_value_per_lot)
    stepped     = math.floor(raw_lot / lot_step) * lot_step
    return max(min_lot, min(max_lot, round(stepped, 2)))


def get_personalized_sizing(
    price:       float | None = None,
    sl_distance: float | None = None,
) -> dict[str, Any]:
    """
    Return personalized position sizing based on the current user profile.

    If price and sl_distance are provided, also computes suggested_lot and
    position_value.  Safe to call even when they are None.

    Returns:
        capital, risk_pct, risk_label, risk_icon, risk_amount
        (+ suggested_lot, position_value if price/sl_distance given)
    """
    profile    = load_profile()
    capital    = float(profile.get("capital",      DEFAULT_PROFILE["capital"]))
    risk_level = str  (profile.get("risk_profile", "moderate"))
    preset     = RISK_PRESETS.get(risk_level, RISK_PRESETS["moderate"])
    risk_pct   = preset["risk_pct"]
    risk_amount = round(capital * risk_pct / 100.0, 2)

    result: dict[str, Any] = {
        "capital":      capital,
        "risk_pct":     risk_pct,
        "risk_label":   preset["label"],
        "risk_icon":    preset["icon"],
        "risk_amount":  risk_amount,
    }

    if price is not None and sl_distance is not None and sl_distance > 0:
        lot = compute_suggested_lot(
            capital     = capital,
            risk_pct    = risk_pct,
            sl_distance = sl_distance,
        )
        result["suggested_lot"]  = lot
        result["position_value"] = round(price * lot * 100, 2)

    return result


def format_profile_summary(profile: dict[str, Any] | None = None) -> str:
    """Return a compact, emoji-rich one-block summary for Telegram messages."""
    if profile is None:
        profile = load_profile()
    capital    = profile.get("capital",      DEFAULT_PROFILE["capital"])
    risk_level = profile.get("risk_profile", "moderate")
    preset     = RISK_PRESETS.get(risk_level, RISK_PRESETS["moderate"])
    risk_pct   = preset["risk_pct"]
    risk_amount = round(capital * risk_pct / 100.0, 2)
    updated    = profile.get("updated_at") or "—"

    return (
        f"💼 Capital:  ${capital:,.2f}\n"
        f"{preset['icon']} Risk:     {preset['label']}  ({risk_pct}% / trade = ${risk_amount:,.2f})\n"
        f"🕐 Updated: {updated}"
    )
