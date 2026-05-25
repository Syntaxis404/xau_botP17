"""
mt5_broker_compat.py
────────────────────
MT5 / Exness execution compatibility layer.

This module runs AFTER the institutional risk engine (adaptive engine,
ATR multipliers, regime-based widening, smart trade manager, execution
intelligence) has produced its dynamic SL/TP.  It never replaces or
shrinks those levels — it only makes the smallest adjustment required to
satisfy broker constraints before the order is sent.

What it does (in order):
  1.  Fetch a live tick  — use real bid/ask for the fill price, not the
      stale yfinance price that was used for signal generation.
  2.  Read symbol_info   — resolve digits, point, trade_stops_level,
      freeze_level, volume_step, and supported filling modes at runtime.
  3.  Normalise prices   — round fill_price / SL / TP to the symbol's
      decimal precision (e.g. 2 for XAUUSDm).
  4.  Enforce minimum stop distance — if the institutional SL or TP is
      within the broker's required distance from the current price,
      EXPAND it outward just enough to comply.  The expansion always
      preserves the original direction and is proportional so RR is
      barely affected.
  5.  Normalise lot size — round volume down to the nearest volume_step
      and clamp to [volume_min, volume_max].
  6.  Detect filling mode — query symbol_info.filling_mode bitmask and
      return the correct MT5 constant (IOC → FOK → RETURN priority).

Exness / XAUUSDm specifics handled:
  ┌──────────────────────────────────┬──────────────────────────────────┐
  │ Constraint                       │ Typical Exness XAUUSDm value     │
  ├──────────────────────────────────┼──────────────────────────────────┤
  │ digits                           │ 2                                │
  │ point                            │ 0.01                             │
  │ trade_stops_level (points)       │ 0–100 (varies; queried live)     │
  │ freeze_level      (points)       │ 0     (Exness sets this to 0)    │
  │ volume_min / max / step          │ 0.01 / 500 / 0.01               │
  │ filling_mode bitmask             │ 1 = FOK, 2 = IOC, 4 = RETURN     │
  │ ORDER_FILLING_IOC  (Standard)    │ preferred for market orders      │
  │ ORDER_FILLING_FOK  (Pro/Raw)     │ fallback when IOC unsupported    │
  └──────────────────────────────────┴──────────────────────────────────┘

Usage (called exclusively from mt5_connector.open_trade):
    from mt5_broker_compat import prepare_order

    prep = prepare_order(
        signal="BUY", price=stale_yfinance_price,
        sl=institutional_sl, tp=institutional_tp,
        volume=0.05, mt5_module=_mt5, active_symbol="XAUUSDm",
    )
    if prep.changes:
        print("Broker adjustments:", prep.changes)
    # Use prep.fill_price, prep.sl, prep.tp, prep.volume, prep.fill_mode
    # in the order request dict.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


# ── Conservative Exness / XAUUSDm fallbacks ───────────────────────────────────
# Used ONLY when symbol_info is unreachable.  When MT5 is connected these
# values are always replaced by the live symbol_info query.
_FALLBACK_DIGITS         = 2
_FALLBACK_POINT          = 0.01
_FALLBACK_STOPS_LEVEL    = 100   # pts — intentionally generous fallback
_FALLBACK_FREEZE_LEVEL   = 0
_FALLBACK_VOL_MIN        = 0.01
_FALLBACK_VOL_MAX        = 500.0
_FALLBACK_VOL_STEP       = 0.01

# Extra margin (in broker points) added on top of trade_stops_level to
# absorb the tick movement between constraint-check and order_send.
_SAFETY_BUFFER_PTS: int = 10


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class SymbolConstraints:
    """Broker constraints resolved from symbol_info at runtime."""
    symbol:         str
    digits:         int   = _FALLBACK_DIGITS
    point:          float = _FALLBACK_POINT
    stops_level:    int   = _FALLBACK_STOPS_LEVEL   # effective (max of stops + freeze)
    freeze_level:   int   = _FALLBACK_FREEZE_LEVEL
    vol_min:        float = _FALLBACK_VOL_MIN
    vol_max:        float = _FALLBACK_VOL_MAX
    vol_step:       float = _FALLBACK_VOL_STEP
    filling_mode:   int   = 0    # MT5 ORDER_FILLING_* constant; 0 = unknown
    spread_pts:     int   = 0
    source:         str   = "fallback"   # "live" | "fallback"

    @property
    def min_stop_price(self) -> float:
        """Minimum price distance between order price and SL/TP."""
        return round((self.stops_level + _SAFETY_BUFFER_PTS) * self.point,
                     self.digits + 2)


@dataclass
class OrderPrep:
    """Broker-validated, ready-to-send order parameters."""
    fill_price:  float                  # live ask (BUY) / bid (SELL); stale fallback
    sl:          float                  # broker-safe stop loss
    tp:          float                  # broker-safe take profit
    volume:      float                  # volume_step-normalised lot size
    fill_mode:   int                    # MT5 ORDER_FILLING_* constant
    constraints: SymbolConstraints
    changes:     list[str]  = field(default_factory=list)
    live_tick:   bool       = False     # True  → fill_price from live tick
                                        # False → stale yfinance fallback


# ── Internal helpers ──────────────────────────────────────────────────────────

def _norm_price(price: float, digits: int) -> float:
    return round(price, digits)


def _norm_lot(lot: float, vol_min: float, vol_max: float, vol_step: float) -> float:
    """Round lot DOWN to nearest vol_step; clamp to [vol_min, vol_max]."""
    if vol_step <= 0:
        vol_step = 0.01
    floored = math.floor(lot / vol_step) * vol_step
    floored = round(floored, 8)   # eliminate floating-point noise
    return max(vol_min, min(vol_max, floored))


def _get_fill_mode_constant(fill_bits: int, mt5_module: Any) -> int:
    """
    Decode symbol_info.filling_mode bitmask to the correct MT5 constant.

    Exness bitmask values (per MT5 documentation):
      bit 0 (value 1) → ORDER_FILLING_FOK
      bit 1 (value 2) → ORDER_FILLING_IOC
      bit 2 (value 4) → ORDER_FILLING_RETURN

    Priority: IOC preferred (best for market orders), then FOK, then RETURN.
    """
    try:
        ioc    = getattr(mt5_module, "ORDER_FILLING_IOC",    1)
        fok    = getattr(mt5_module, "ORDER_FILLING_FOK",    0)
        ret    = getattr(mt5_module, "ORDER_FILLING_RETURN", 2)

        if fill_bits & 2:   return ioc     # IOC supported
        if fill_bits & 1:   return fok     # FOK supported
        if fill_bits & 4:   return ret     # RETURN supported
        return ioc                         # unknown — default to IOC
    except Exception:
        return 1                           # hard fallback


# ── Public API ────────────────────────────────────────────────────────────────

def get_symbol_constraints(symbol: str, mt5_module: Any) -> SymbolConstraints:
    """
    Query MT5 terminal for symbol constraints at runtime.

    Falls back to conservative Exness/XAUUSDm defaults if symbol_info
    is unavailable (e.g. symbol not yet selected, connection issue).
    """
    try:
        info = mt5_module.symbol_info(symbol)
        if info is None:
            print(f"[BrokerCompat] symbol_info({symbol!r}) returned None "
                  f"— using conservative defaults")
            return SymbolConstraints(symbol=symbol, source="fallback")

        stops_lv  = int(getattr(info, "trade_stops_level", _FALLBACK_STOPS_LEVEL))
        freeze_lv = int(getattr(info, "freeze_level",      _FALLBACK_FREEZE_LEVEL))
        # Effective distance = max of the two; both must be respected
        effective = max(stops_lv, freeze_lv)

        fill_bits = int(getattr(info, "filling_mode", 0))
        fill_mode = _get_fill_mode_constant(fill_bits, mt5_module)

        c = SymbolConstraints(
            symbol       = symbol,
            digits       = int(getattr(info, "digits",      _FALLBACK_DIGITS)),
            point        = float(getattr(info, "point",     _FALLBACK_POINT)),
            stops_level  = effective,
            freeze_level = freeze_lv,
            vol_min      = float(getattr(info, "volume_min",  _FALLBACK_VOL_MIN)),
            vol_max      = float(getattr(info, "volume_max",  _FALLBACK_VOL_MAX)),
            vol_step     = float(getattr(info, "volume_step", _FALLBACK_VOL_STEP)),
            filling_mode = fill_mode,
            spread_pts   = int(getattr(info, "spread",      0)),
            source       = "live",
        )
        print(
            f"[BrokerCompat] {symbol} constraints — "
            f"digits={c.digits}  point={c.point}  "
            f"stops_level={c.stops_level}pts  freeze={c.freeze_level}pts  "
            f"min_stop_price={c.min_stop_price:.{c.digits}f}  "
            f"fill_bits={fill_bits:#04x}"
        )
        return c

    except Exception as exc:
        print(f"[BrokerCompat] get_symbol_constraints error: {exc} — using defaults")
        return SymbolConstraints(symbol=symbol, source="fallback")


def enforce_min_stop_distance(
    signal:     str,
    fill_price: float,
    sl:         float,
    tp:         float,
    min_dist:   float,
    digits:     int,
) -> tuple[float, float, list[str]]:
    """
    Expand SL / TP outward if they violate the broker minimum distance.

    The institutional logic sets the *desired* distance; this function
    only increases it when the broker would reject the order.
    Direction and risk/reward character are preserved.

    Returns (adjusted_sl, adjusted_tp, change_log).
    """
    changes: list[str] = []
    adj_sl = sl
    adj_tp = tp

    if signal == "BUY":
        # SL must be at least min_dist BELOW fill_price
        required_sl = _norm_price(fill_price - min_dist, digits)
        if adj_sl > required_sl:
            changes.append(
                f"BUY SL expanded {adj_sl:.{digits}f} → {required_sl:.{digits}f} "
                f"[dist {fill_price - adj_sl:.{digits}f} < min {min_dist:.{digits}f}]"
            )
            adj_sl = required_sl

        # TP must be at least min_dist ABOVE fill_price
        required_tp = _norm_price(fill_price + min_dist, digits)
        if adj_tp < required_tp:
            changes.append(
                f"BUY TP expanded {adj_tp:.{digits}f} → {required_tp:.{digits}f} "
                f"[dist {adj_tp - fill_price:.{digits}f} < min {min_dist:.{digits}f}]"
            )
            adj_tp = required_tp

    else:  # SELL
        # SL must be at least min_dist ABOVE fill_price
        required_sl = _norm_price(fill_price + min_dist, digits)
        if adj_sl < required_sl:
            changes.append(
                f"SELL SL expanded {adj_sl:.{digits}f} → {required_sl:.{digits}f} "
                f"[dist {adj_sl - fill_price:.{digits}f} < min {min_dist:.{digits}f}]"
            )
            adj_sl = required_sl

        # TP must be at least min_dist BELOW fill_price
        required_tp = _norm_price(fill_price - min_dist, digits)
        if adj_tp > required_tp:
            changes.append(
                f"SELL TP expanded {adj_tp:.{digits}f} → {required_tp:.{digits}f} "
                f"[dist {fill_price - adj_tp:.{digits}f} < min {min_dist:.{digits}f}]"
            )
            adj_tp = required_tp

    return adj_sl, adj_tp, changes


def prepare_order(
    signal:       str,
    price:        float,
    sl:           float,
    tp:           float,
    volume:       float,
    mt5_module:   Any,
    active_symbol: str,
) -> OrderPrep:
    """
    Full broker compatibility pre-flight for an MT5 market order.

    This is the single entry point — call it in mt5_connector.open_trade()
    immediately before constructing the order request dict.

    Args:
        signal:        "BUY" or "SELL"
        price:         Stale reference price (yfinance / last known)
        sl:            Institutional stop loss (from adaptive engine / ATR / risk)
        tp:            Institutional take profit
        volume:        Lot size (from risk engine)
        mt5_module:    The imported MetaTrader5 module (_mt5 in connector)
        active_symbol: Broker symbol string (e.g. "XAUUSDm")

    Returns:
        OrderPrep with:
          .fill_price — live ask (BUY) or bid (SELL); stale fallback
          .sl         — broker-safe stop loss  (≥ institutional; never smaller)
          .tp         — broker-safe take profit (≥ institutional; never closer)
          .volume     — lot-step-normalised volume
          .fill_mode  — correct MT5 ORDER_FILLING_* constant
          .changes    — list of human-readable adjustments made
    """
    changes: list[str] = []

    # ── Step 1: Live tick → real fill price ───────────────────────────────────
    fill_price = price
    live_tick  = False
    try:
        tick = mt5_module.symbol_info_tick(active_symbol)
        if tick is not None:
            live_price = tick.ask if signal == "BUY" else tick.bid
            if live_price > 0:
                if abs(live_price - price) > 50:
                    # Large divergence — stale yfinance data; log clearly
                    changes.append(
                        f"Price updated from stale yfinance {price:.2f} → "
                        f"live {'ask' if signal == 'BUY' else 'bid'} {live_price:.2f} "
                        f"(Δ {live_price - price:+.2f})"
                    )
                fill_price = live_price
                live_tick  = True
        else:
            changes.append(
                f"symbol_info_tick returned None — using yfinance price {price:.2f} as fallback"
            )
    except Exception as tick_err:
        changes.append(
            f"Tick fetch failed ({tick_err}) — using yfinance price {price:.2f} as fallback"
        )

    # ── Step 2: Symbol constraints from live symbol_info ─────────────────────
    c = get_symbol_constraints(active_symbol, mt5_module)

    # ── Step 3: Normalise prices to symbol precision ──────────────────────────
    norm_fp = _norm_price(fill_price, c.digits)
    norm_sl = _norm_price(sl,         c.digits)
    norm_tp = _norm_price(tp,         c.digits)

    if norm_sl != sl:
        changes.append(f"SL digits-normalised: {sl} → {norm_sl}")
    if norm_tp != tp:
        changes.append(f"TP digits-normalised: {tp} → {norm_tp}")
    if norm_fp != fill_price:
        changes.append(f"Fill price digits-normalised: {fill_price} → {norm_fp}")

    fill_price, sl, tp = norm_fp, norm_sl, norm_tp

    # ── Step 4: Enforce minimum stop distance (expand only if needed) ─────────
    min_dist = c.min_stop_price
    adj_sl, adj_tp, dist_changes = enforce_min_stop_distance(
        signal=signal,
        fill_price=fill_price,
        sl=sl,
        tp=tp,
        min_dist=min_dist,
        digits=c.digits,
    )
    changes.extend(dist_changes)
    sl, tp = adj_sl, adj_tp

    # ── Step 5: Normalise lot size to volume_step ─────────────────────────────
    norm_vol = _norm_lot(volume, c.vol_min, c.vol_max, c.vol_step)
    if norm_vol != volume:
        changes.append(
            f"Volume lot-step-normalised: {volume} → {norm_vol} "
            f"(step={c.vol_step}, min={c.vol_min})"
        )
    volume = norm_vol

    # ── Summary log ───────────────────────────────────────────────────────────
    d = c.digits
    if changes:
        print(
            f"[BrokerCompat] {signal} {active_symbol}  "
            f"fill={fill_price:.{d}f}  SL={sl:.{d}f}  TP={tp:.{d}f}  "
            f"vol={volume}  mode={c.filling_mode}  "
            f"({len(changes)} adjustment(s))"
        )
        for chg in changes:
            print(f"  ↳ {chg}")
    else:
        print(
            f"[BrokerCompat] {signal} {active_symbol}  "
            f"fill={fill_price:.{d}f}  SL={sl:.{d}f}  TP={tp:.{d}f}  "
            f"vol={volume}  mode={c.filling_mode}  "
            f"✓ all constraints met (min_dist={min_dist:.{d}f})"
        )

    return OrderPrep(
        fill_price   = fill_price,
        sl           = sl,
        tp           = tp,
        volume       = volume,
        fill_mode    = c.filling_mode,
        constraints  = c,
        changes      = changes,
        live_tick    = live_tick,
    )


# ── Retry helper ──────────────────────────────────────────────────────────────

def is_invalid_stops_error(retcode: int | None) -> bool:
    """Return True for the MT5 retcode that means 'invalid stops'."""
    return retcode == 10016


def widen_stops_for_retry(
    signal:     str,
    fill_price: float,
    sl:         float,
    tp:         float,
    digits:     int,
    point:      float,
    extra_pts:  int = 20,
) -> tuple[float, float]:
    """
    Emergency widening for a retry after a 10016 (invalid stops) rejection.

    Pushes both SL and TP outward by `extra_pts` broker points beyond
    their current positions.  Only called when the broker explicitly
    rejected the stops — the adaptive engine's original distances are
    preserved as a floor (we never move stops closer).
    """
    delta = extra_pts * point
    if signal == "BUY":
        new_sl = _norm_price(sl - delta, digits)
        new_tp = _norm_price(tp + delta, digits)
    else:
        new_sl = _norm_price(sl + delta, digits)
        new_tp = _norm_price(tp - delta, digits)
    print(
        f"[BrokerCompat] Retry widen ×{extra_pts}pts: "
        f"SL {sl:.{digits}f}→{new_sl:.{digits}f}  "
        f"TP {tp:.{digits}f}→{new_tp:.{digits}f}"
    )
    return new_sl, new_tp
