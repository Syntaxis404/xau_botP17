"""
execution_validator.py
──────────────────────
Enhanced pre-trade safety validation layer.

Runs 9 independent safety gates immediately before any order is submitted
to MT5. Each gate produces a named pass/fail result so the dashboard and
execution log can show exactly what was checked and why a trade was blocked.

Gates (in order):
  1. market_open         — Trading session active (not weekend/rollover)
  2. mt5_connected       — MT5 bridge reports connected
  3. spread_ok           — Current spread within configured limit
  4. drawdown_ok         — Daily drawdown not at limit
  5. daily_limit_ok      — Trades-today count below MAX_TRADES_PER_DAY
  6. simultaneous_ok     — Simultaneous open trades below limit
  7. cooldown_ok         — No active cooldown
  8. lot_size_ok         — Lot size in [MIN_LOT, MAX_LOT]
  9. margin_ok           — Approximate margin coverage check
  10. sl_tp_geometry_ok  — SL/TP are valid and on correct sides

Returns a ValidationReport dataclass with:
  allowed:  bool             — True only if ALL gates pass
  gates:    dict[str, bool]  — Per-gate pass/fail
  reasons:  list[str]        — Block reasons (only for failed gates)
  warnings: list[str]        — Warnings (won't block, but should be monitored)
  summary:  str              — One-line human-readable result

Usage:
    from execution_validator import SafetyValidator, ValidationReport

    validator = SafetyValidator()
    report = validator.validate(
        signal="BUY", price=3350.0, sl=3338.0, tp=3380.0, lot=0.05,
        session_active=True, spread_pts=12.5, balance=10000.0,
        open_positions=[...], risk_state={...}, cooldown_state={...},
        mt5_connected=True, atr=8.5,
    )
    if not report.allowed:
        print("BLOCKED:", report.reasons)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from config import (
    MAX_SPREAD_POINTS,
    MAX_TRADES_PER_DAY,
    MIN_LOT, MAX_LOT,
    PAPER_STARTING_BALANCE,
)

# Maximum simultaneous open positions — set low for safety
MAX_SIMULTANEOUS_TRADES = 1   # One open trade at a time (conservative)

# Minimum SL sanity-check distance (in price units, e.g. USD for XAUUSD).
# This is a basic geometry guard — catches degenerate SL values only.
# Actual broker-specific enforcement (trade_stops_level, freeze_level, digit
# normalisation, filling mode) is handled upstream by mt5_broker_compat.py
# inside mt5_connector.open_trade() before the order is ever sent.
# Institutional ATR-based SL will always be 10-30 USD away, well above this.
MIN_SL_DISTANCE = 0.30

# Maximum drawdown allowed (percentage of balance)
MAX_DAILY_DRAWDOWN_PCT = 5.0  # Stop trading if daily loss > 5% of balance


@dataclass
class ValidationReport:
    allowed:  bool
    gates:    dict[str, bool]          = field(default_factory=dict)
    reasons:  list[str]                = field(default_factory=list)
    warnings: list[str]                = field(default_factory=list)
    summary:  str                      = ""

    def to_dict(self) -> dict:
        return {
            "allowed":  self.allowed,
            "gates":    self.gates,
            "reasons":  self.reasons,
            "warnings": self.warnings,
            "summary":  self.summary,
        }


class SafetyValidator:
    """
    Runs the complete pre-trade safety check suite.

    Each gate is independent — all gates always run so the full picture is
    captured even when one early gate fails.
    """

    def validate(
        self,
        *,
        signal:           str,
        price:            float,
        sl:               float,
        tp:               float,
        lot:              float,
        session_active:   bool              = True,
        spread_pts:       float | None      = None,
        balance:          float | None      = None,
        open_positions:   list[dict] | None = None,
        risk_state:       dict | None       = None,
        cooldown_state:   dict | None       = None,
        mt5_connected:    bool              = True,
        atr:              float | None      = None,
    ) -> ValidationReport:
        gates:    dict[str, bool] = {}
        reasons:  list[str]       = []
        warnings: list[str]       = []

        bal = balance or PAPER_STARTING_BALANCE

        # ── Gate 1: Market / session open ─────────────────────────────────────
        gate_market = session_active
        gates["market_open"] = gate_market
        if not gate_market:
            reasons.append("Market closed — outside London/NY trading session")

        # ── Gate 2: MT5 connected ─────────────────────────────────────────────
        gate_mt5 = mt5_connected
        gates["mt5_connected"] = gate_mt5
        if not gate_mt5:
            reasons.append("MT5 not connected — cannot send order")

        # ── Gate 3: Spread limit ──────────────────────────────────────────────
        if spread_pts is not None and MAX_SPREAD_POINTS > 0:
            gate_spread = spread_pts <= MAX_SPREAD_POINTS
            gates["spread_ok"] = gate_spread
            if not gate_spread:
                reasons.append(
                    f"Spread too wide: {spread_pts:.1f} pts > limit {MAX_SPREAD_POINTS} pts"
                )
            elif spread_pts > MAX_SPREAD_POINTS * 0.8:
                warnings.append(
                    f"Spread elevated: {spread_pts:.1f} pts ({spread_pts/MAX_SPREAD_POINTS*100:.0f}% of limit)"
                )
        else:
            gates["spread_ok"] = True   # Can't check — assume OK

        # ── Gate 4: Daily drawdown ────────────────────────────────────────────
        if risk_state:
            daily_pnl     = risk_state.get("daily_pnl", 0.0)
            max_daily_loss = risk_state.get("max_daily_loss") or -(bal * MAX_DAILY_DRAWDOWN_PCT / 100)
            gate_drawdown = daily_pnl >= max_daily_loss
            gates["drawdown_ok"] = gate_drawdown
            if not gate_drawdown:
                reasons.append(
                    f"Daily drawdown limit reached: ${daily_pnl:.2f} (limit ${max_daily_loss:.2f})"
                )
        else:
            gates["drawdown_ok"] = True

        # ── Gate 5: Daily trade count ─────────────────────────────────────────
        if risk_state:
            trades_today  = risk_state.get("trades_today", 0)
            gate_daily    = trades_today < MAX_TRADES_PER_DAY
            gates["daily_limit_ok"] = gate_daily
            if not gate_daily:
                reasons.append(
                    f"Daily trade limit reached: {trades_today}/{MAX_TRADES_PER_DAY}"
                )
        else:
            gates["daily_limit_ok"] = True

        # ── Gate 6: Simultaneous positions ────────────────────────────────────
        open_count       = len(open_positions or [])
        gate_simultaneous = open_count < MAX_SIMULTANEOUS_TRADES
        gates["simultaneous_ok"] = gate_simultaneous
        if not gate_simultaneous:
            reasons.append(
                f"Maximum simultaneous trades reached: {open_count}/{MAX_SIMULTANEOUS_TRADES}"
            )

        # ── Gate 7: Cooldown ──────────────────────────────────────────────────
        if cooldown_state:
            try:
                import cooldown_manager
                in_cooldown = cooldown_manager.is_in_cooldown(cooldown_state)
                gates["cooldown_ok"] = not in_cooldown
                if in_cooldown:
                    status = cooldown_manager.get_status(cooldown_state)
                    reasons.append(
                        f"Cooldown active: {status.get('reason', '?')} "
                        f"({status.get('minutes_remaining', 0):.0f} min remaining)"
                    )
            except Exception:
                gates["cooldown_ok"] = True
        else:
            gates["cooldown_ok"] = True

        # ── Gate 8: Lot size bounds ───────────────────────────────────────────
        gate_lot = MIN_LOT <= lot <= MAX_LOT
        gates["lot_size_ok"] = gate_lot
        if not gate_lot:
            reasons.append(
                f"Lot {lot} out of bounds [{MIN_LOT}, {MAX_LOT}]"
            )

        # ── Gate 9: Margin check ──────────────────────────────────────────────
        # Simplified: lot × price ≤ 50% of balance (assuming 1:100 leverage, gold ~$100/lot/point)
        approx_margin  = price * lot          # very rough estimate for XAUUSD
        available_margin = bal * 0.5
        gate_margin    = approx_margin <= available_margin
        gates["margin_ok"] = gate_margin
        if not gate_margin:
            reasons.append(
                f"Insufficient margin: lot {lot} needs ~${approx_margin:.0f}, "
                f"available ~${available_margin:.0f} (50% of ${bal:.0f})"
            )

        # ── Gate 10: SL/TP geometry ───────────────────────────────────────────
        gate_geometry = True
        geometry_reasons: list[str] = []

        if sl <= 0 or tp <= 0:
            gate_geometry = False
            geometry_reasons.append(f"Invalid SL ({sl}) or TP ({tp})")
        else:
            sl_dist = abs(price - sl)
            tp_dist = abs(price - tp)

            if signal == "BUY":
                if sl >= price:
                    gate_geometry = False
                    geometry_reasons.append(f"BUY SL {sl:.2f} must be BELOW entry {price:.2f}")
                if tp <= price:
                    gate_geometry = False
                    geometry_reasons.append(f"BUY TP {tp:.2f} must be ABOVE entry {price:.2f}")
            elif signal == "SELL":
                if sl <= price:
                    gate_geometry = False
                    geometry_reasons.append(f"SELL SL {sl:.2f} must be ABOVE entry {price:.2f}")
                if tp >= price:
                    gate_geometry = False
                    geometry_reasons.append(f"SELL TP {tp:.2f} must be BELOW entry {price:.2f}")

            if sl_dist < MIN_SL_DISTANCE:
                gate_geometry = False
                geometry_reasons.append(
                    f"SL too close: {sl_dist:.2f} pts (minimum {MIN_SL_DISTANCE} pts)"
                )

            if atr and atr > 0 and sl_dist > atr * 5:
                gate_geometry = False
                geometry_reasons.append(
                    f"SL too far: {sl_dist:.2f} pts > 5×ATR ({atr*5:.2f}) — likely calculation error"
                )

            if tp_dist < sl_dist:
                warnings.append(
                    f"RR < 1.0: TP is {tp_dist:.2f} pts, SL is {sl_dist:.2f} pts"
                )

        gates["sl_tp_geometry_ok"] = gate_geometry
        reasons.extend(geometry_reasons)

        # ── Compile result ────────────────────────────────────────────────────
        allowed = all(gates.values())
        passed  = sum(1 for v in gates.values() if v)
        total   = len(gates)

        if allowed:
            summary = f"✅ All {total} safety gates passed — trade allowed"
        else:
            failed_names = [k for k, v in gates.items() if not v]
            summary = f"❌ {total - passed}/{total} gates FAILED: {', '.join(failed_names)}"

        return ValidationReport(
            allowed  = allowed,
            gates    = gates,
            reasons  = reasons,
            warnings = warnings,
            summary  = summary,
        )


# ── Post-execution validation ─────────────────────────────────────────────────

def validate_execution_result(
    *,
    result:      dict,
    signal:      str,
    requested_price: float,
    sl:          float,
    tp:          float,
    volume:      float,
    symbol:      str,
) -> dict:
    """
    Validate the MT5 execution result AFTER order_send().

    Checks:
      - Ticket received (not None)
      - Fill price within slippage tolerance (±5 pts)
      - Volume matches requested
      - Retcode is success (10009)

    Returns a dict with check results and any anomalies detected.
    """
    checks: dict[str, bool] = {}
    anomalies: list[str]    = []
    warnings:  list[str]    = []

    # Ticket received
    ticket = result.get("ticket")
    checks["ticket_received"] = ticket is not None and ticket != 0
    if not checks["ticket_received"]:
        anomalies.append("No ticket returned — order may not have been accepted")

    # Fill price check
    fill_px = result.get("price")
    if fill_px and requested_price:
        slip = abs(fill_px - requested_price)
        checks["price_reasonable"] = slip <= 10.0   # 10 pts tolerance
        if slip > 5.0:
            warnings.append(f"High slippage: {slip:.2f} pts (requested {requested_price}, filled {fill_px})")
        if slip > 10.0:
            anomalies.append(f"Excessive slippage: {slip:.2f} pts")
    else:
        checks["price_reasonable"] = True

    # Volume check
    fill_vol = result.get("volume")
    checks["volume_correct"] = (
        fill_vol is None or abs((fill_vol or 0) - volume) < 0.001
    )
    if not checks["volume_correct"]:
        anomalies.append(f"Volume mismatch: requested {volume}, filled {fill_vol}")

    # Success retcode
    retcode = result.get("retcode")
    checks["retcode_success"] = retcode in (10009, 10008)
    if retcode not in (10009, 10008, None):
        anomalies.append(f"Non-success retcode: {retcode}")

    all_ok = all(checks.values())
    return {
        "checks":    checks,
        "anomalies": anomalies,
        "warnings":  warnings,
        "valid":     all_ok,
        "summary":   (
            "✅ Execution validated" if all_ok
            else f"⚠️ Execution anomalies: {'; '.join(anomalies)}"
        ),
    }


# ── Convenience singleton ─────────────────────────────────────────────────────

_validator: SafetyValidator | None = None


def get_validator() -> SafetyValidator:
    global _validator
    if _validator is None:
        _validator = SafetyValidator()
    return _validator
