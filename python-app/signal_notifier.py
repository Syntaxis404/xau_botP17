"""
signal_notifier.py
──────────────────
SIGNALS_ONLY mode: format and send rich Telegram signal messages.

Tiers & minimum threshold
──────────────────────────
  EXTREME  ≥ 85   → always send  🔥
  HIGH     ≥ 70   → always send  ⭐
  MEDIUM   50-69  → only send if SIGNALS_SEND_MEDIUM = True  🟡
  LOW       < 50  → never send   ⚪

Call: send_signal_notification(...)
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from config import (
    SIGNALS_ONLY,
    SIGNALS_MIN_QUALITY,
    SIGNALS_HIGH_CONF_THRESHOLD,
    SIGNALS_ENABLED,
    SIGNALS_SEND_MEDIUM,
)
from signal_store import (
    compute_confidence,
    grade_confidence,
    log_signal,
    update_outcomes,
    get_active_signals,
    QUALITY_TIERS,
)

# ── Helpers ───────────────────────────────────────────────────────────────────

_QUALITY_ORDER = {"EXTREME": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}


def _should_send(quality: str) -> bool:
    """Return True if this quality tier should be sent based on config."""
    min_q = SIGNALS_MIN_QUALITY.upper()
    return _QUALITY_ORDER.get(quality, 0) >= _QUALITY_ORDER.get(min_q, 3)


def _is_signals_enabled() -> bool:
    """
    Check runtime toggle from trades/signal_config.json.
    Falls back to config.SIGNALS_ENABLED.
    """
    try:
        from config import TRADES_DIR
        cfg_path = os.path.join(TRADES_DIR, "signal_config.json")
        with open(cfg_path) as fh:
            cfg = json.load(fh)
        return bool(cfg.get("signals_enabled", SIGNALS_ENABLED))
    except Exception:
        return SIGNALS_ENABLED


def _min_confidence_threshold() -> float:
    """Read runtime minimum confidence from signal_config.json."""
    try:
        from config import TRADES_DIR
        cfg_path = os.path.join(TRADES_DIR, "signal_config.json")
        with open(cfg_path) as fh:
            cfg = json.load(fh)
        return float(cfg.get("min_confidence", 70))
    except Exception:
        return 70.0


# ── Message formatters ────────────────────────────────────────────────────────

def _direction_emoji(direction: str) -> str:
    return "🟢" if direction == "BUY" else "🔴"


def _quality_banner(quality: str, confidence: float) -> str:
    info = QUALITY_TIERS.get(quality, QUALITY_TIERS["LOW"])
    return f"{info['icon']} Señal {info['label']}  {confidence:.0f}%"


def _reasons_block(reasons: list[str], score: float) -> str:
    if not reasons:
        return ""
    lines = "\n".join(f"  • {r}" for r in reasons[:6])
    return (
        f"\n── Análisis técnico ─────────────────────\n"
        f"🎯 Score setup:      {score:.0f}/100\n"
        f"{lines}"
    )


def _profile_block(
    balance:       float,
    risk_pct:      float,
    lot:           float,
    risk_usd:      float,
    confidence:    float,
    high_threshold: float,
) -> str:
    boost_line = ""
    if confidence >= high_threshold:
        boost_pct = round((confidence - high_threshold) / (100 - high_threshold) * 20, 0)
        boost_lot = round(lot * (1 + boost_pct / 100), 2)
        boost_line = (
            f"\n🚀 Alta confianza — lotaje +{boost_pct:.0f}% = {boost_lot} lots sugeridos"
        )
    return (
        f"\n── Tu perfil ────────────────────────────\n"
        f"💼 Capital:          ${balance:,.0f}\n"
        f"⚖️  Riesgo:           {risk_pct:.1f}%  (${risk_usd:.0f})\n"
        f"📦 Lotaje sugerido:  {lot} lots"
        f"{boost_line}"
    )


def format_signal_message(
    direction:       str,
    entry_price:     float,
    stop_loss:       float,
    take_profit:     float,
    lot:             float,
    risk_usd:        float,
    confidence:      float,
    quality:         str,
    score:           float,
    strategy:        str,
    session:         str,
    regime:          str,
    volatility:      str,
    atr:             float,
    rsi_5m:          float,
    balance:         float,
    risk_pct:        float,
    eq_score:        float | None,
    ai_conf:         float | None,
    ai_classification: str | None,
    reasons:         list[str],
    signal_id:       int,
    timestamp:       str,
    high_threshold:  float = 88.0,
) -> str:
    """Build the full rich Telegram signal message."""
    sl_pts = round(abs(entry_price - stop_loss),   2)
    tp_pts = round(abs(entry_price - take_profit), 2)
    rr     = round(tp_pts / sl_pts, 2) if sl_pts > 0 else "N/A"
    d_emoji = _direction_emoji(direction)

    header = (
        f"{'🔥' if quality == 'EXTREME' else '⭐'} SEÑAL #{signal_id} — {d_emoji} {direction} XAUUSD\n"
        f"{'─' * 40}\n"
        f"{_quality_banner(quality, confidence)}"
    )

    entry_block = (
        f"\n\n── Niveles de entrada ────────────────────\n"
        f"💰 Entrada:          {entry_price}\n"
        f"🛑 Stop Loss:        {stop_loss}  ({sl_pts} pts)\n"
        f"🎯 Take Profit:      {take_profit}  ({tp_pts} pts)\n"
        f"📊 R:R Ratio:        1:{rr}\n"
        f"📈 ATR:              {atr:.2f}"
    )

    context_block = (
        f"\n\n── Contexto de mercado ───────────────────\n"
        f"🕐 Sesión:           {session}\n"
        f"🌐 Régimen:          {regime}  ({volatility})\n"
        f"📡 RSI(5M):          {rsi_5m:.1f}\n"
        f"🧠 Estrategia:       {strategy or 'Auto'}"
    )

    scores_block = (
        f"\n\n── Scores de calidad ─────────────────────\n"
        f"🎯 Setup:            {score:.0f}/100"
    )
    if eq_score is not None:
        scores_block += f"\n🔬 Entrada:          {eq_score:.0f}/100"
    if ai_conf is not None:
        cls_label = (ai_classification or "").upper()
        scores_block += f"\n🤖 IA:               {ai_conf:.0f}%  ({cls_label})"
    scores_block += f"\n🏅 Confianza total:  {confidence:.0f}%  [{quality}]"

    reasons_block = _reasons_block(reasons, score)

    profile_block = _profile_block(
        balance=balance,
        risk_pct=risk_pct,
        lot=lot,
        risk_usd=risk_usd,
        confidence=confidence,
        high_threshold=high_threshold,
    )

    footer = f"\n\n⏰ {timestamp}"

    return (
        header
        + entry_block
        + context_block
        + scores_block
        + ("\n" + reasons_block if reasons_block else "")
        + profile_block
        + footer
    )


# ── Main entry point ──────────────────────────────────────────────────────────

def send_signal_notification(
    signal:         str,
    price:          float,
    stop_loss:      float,
    take_profit:    float,
    lot_info:       dict[str, Any],
    score_result:   dict[str, Any],
    eq_result:      dict[str, Any],
    ai_result:      dict[str, Any],
    adaptive_state: dict[str, Any],
    selection:      dict[str, Any],
    session:        str,
    regime_info:    dict[str, Any],
    atr:            float,
    rsi_5m:         float,
    risk_state:     dict[str, Any],
    balance:        float,
    timestamp:      str,
) -> None:
    """
    Called by paper_trading.py when SIGNALS_ONLY=True and a trade would have
    been opened.  Computes confidence, checks threshold, formats and sends
    the Telegram message, and persists the signal to signal_store.
    """
    # Update outcomes for active signals first
    try:
        outcomes = update_outcomes(price)
        if outcomes:
            from telegram_alerts import send_message as _send
            for _msg in outcomes:
                _send(_msg)
    except Exception as _oe:
        print(f"[signal_notifier] outcome update error: {_oe}")

    # ── Extract scores ────────────────────────────────────────────────────────
    score    = float(score_result.get("score",  50))
    eq_score = float(eq_result.get("score",     50)) if eq_result else None
    ai_market  = ai_result.get("market", {}) if ai_result else {}
    ai_filter  = ai_result.get("trade_filter", {}) if ai_result else {}
    ai_conf    = float(ai_market.get("confidence", 0)) if ai_market else None
    ai_cls     = ai_market.get("classification") if ai_market else None

    # ── Composite confidence ──────────────────────────────────────────────────
    confidence = compute_confidence(score=score, eq_score=eq_score, ai_conf=ai_conf)
    quality    = grade_confidence(confidence)

    # ── Runtime toggle check ──────────────────────────────────────────────────
    if not _is_signals_enabled():
        print(f"[signal_notifier] Signals disabled via runtime toggle — skipping {signal}")
        _persist_unsent(
            signal, price, stop_loss, take_profit, atr,
            lot_info, score, confidence, quality,
            selection, session, regime_info, eq_score,
        )
        return

    # ── Confidence threshold check ────────────────────────────────────────────
    min_conf = _min_confidence_threshold()
    if confidence < min_conf:
        print(
            f"[signal_notifier] Confidence {confidence:.1f}% < threshold {min_conf:.0f}% "
            f"— signal not sent"
        )
        _persist_unsent(
            signal, price, stop_loss, take_profit, atr,
            lot_info, score, confidence, quality,
            selection, session, regime_info, eq_score,
        )
        return

    # ── Quality tier check ────────────────────────────────────────────────────
    if not _should_send(quality):
        print(
            f"[signal_notifier] Quality {quality} below minimum {SIGNALS_MIN_QUALITY} "
            f"— signal not sent"
        )
        _persist_unsent(
            signal, price, stop_loss, take_profit, atr,
            lot_info, score, confidence, quality,
            selection, session, regime_info, eq_score,
        )
        return

    # ── Duplicate active signal guard ─────────────────────────────────────────
    active = get_active_signals()
    if any(a["direction"] == signal for a in active):
        print(f"[signal_notifier] Active {signal} signal already exists — skipping duplicate")
        return

    # ── Build personalized sizing ─────────────────────────────────────────────
    lot      = lot_info.get("lot",        0.01)
    risk_usd = lot_info.get("risk_amount", lot * 10)
    risk_pct = risk_state.get("risk_per_trade_pct", 1.0)
    if risk_pct is None or risk_pct == 0:
        risk_pct = 1.0

    # Try user_profile for personalised lot suggestion
    try:
        from user_profile import load_profile, compute_suggested_lot
        profile = load_profile()
        if profile.get("capital") and profile.get("risk_pct"):
            sl_distance = abs(price - stop_loss)
            pers_lot  = compute_suggested_lot(
                profile["capital"],
                profile["risk_pct"],
                sl_distance,
            )
            lot      = pers_lot
            risk_usd = round(profile["capital"] * profile["risk_pct"] / 100, 2)
            balance  = profile["capital"]
            risk_pct = profile["risk_pct"]
    except Exception as _upe:
        print(f"[signal_notifier] user_profile error (non-fatal): {_upe}")

    # ── Build reasons list from filter result ────────────────────────────────
    # We don't have filter_result here, so build a summary from the data
    reasons: list[str] = []
    regime    = regime_info.get("regime",     "Unknown")
    volatility = regime_info.get("volatility", "Unknown")
    if score >= 80:
        reasons.append(f"Alta calidad de setup ({score:.0f}/100)")
    if eq_score is not None and eq_score >= 75:
        reasons.append(f"Entrada óptima ({eq_score:.0f}/100)")
    if ai_conf is not None and ai_conf >= 70:
        reasons.append(f"IA confirma {ai_cls or ''} ({ai_conf:.0f}% confianza)")
    reasons.append(f"Sesión: {session}")
    reasons.append(f"Régimen: {regime}  Volatilidad: {volatility}")
    strategy_name = selection.get("display_name") or selection.get("name") or "Auto"
    reasons.append(f"Estrategia: {strategy_name}")

    # ── Persist to signal_store ───────────────────────────────────────────────
    sig = log_signal(
        direction=signal,
        entry_price=price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        atr=atr,
        lot=lot,
        score=score,
        confidence=confidence,
        quality=quality,
        strategy=strategy_name,
        session=session,
        regime=regime,
        volatility=volatility,
        eq_score=eq_score,
        reasons=reasons,
        sent=True,
        timestamp=timestamp,
    )

    # ── Format message ────────────────────────────────────────────────────────
    high_threshold = SIGNALS_HIGH_CONF_THRESHOLD
    msg = format_signal_message(
        direction=signal,
        entry_price=price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        lot=lot,
        risk_usd=risk_usd,
        confidence=confidence,
        quality=quality,
        score=score,
        strategy=strategy_name,
        session=session,
        regime=regime,
        volatility=volatility,
        atr=atr,
        rsi_5m=rsi_5m,
        balance=balance,
        risk_pct=risk_pct,
        eq_score=eq_score,
        ai_conf=ai_conf,
        ai_classification=ai_cls,
        reasons=reasons,
        signal_id=sig["id"],
        timestamp=timestamp,
        high_threshold=float(high_threshold),
    )

    # ── Send to Telegram ──────────────────────────────────────────────────────
    try:
        from telegram_alerts import send_message as _send
        _send(msg)
        print(
            f"[signal_notifier] ✅ Signal #{sig['id']} {signal} sent  "
            f"confidence={confidence:.1f}%  quality={quality}"
        )
    except Exception as _te:
        print(f"[signal_notifier] Telegram send error: {_te}")


def _persist_unsent(
    signal:       str,
    price:        float,
    stop_loss:    float,
    take_profit:  float,
    atr:          float,
    lot_info:     dict,
    score:        float,
    confidence:   float,
    quality:      str,
    selection:    dict,
    session:      str,
    regime_info:  dict,
    eq_score:     float | None,
) -> None:
    """Persist a signal that was analyzed but NOT sent (for stats tracking)."""
    try:
        log_signal(
            direction=signal,
            entry_price=price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            atr=atr,
            lot=lot_info.get("lot", 0.01),
            score=score,
            confidence=confidence,
            quality=quality,
            strategy=selection.get("display_name") or selection.get("name"),
            session=session,
            regime=regime_info.get("regime",     "Unknown"),
            volatility=regime_info.get("volatility", "Unknown"),
            eq_score=eq_score,
            sent=False,
        )
    except Exception as _pe:
        print(f"[signal_notifier] persist_unsent error: {_pe}")
