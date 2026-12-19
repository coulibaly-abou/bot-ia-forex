"""Analyse de tendance : un score de -100 (forte baisse) à +100 (forte hausse).

Le score combine cinq signaux classiques, puis est atténué quand le marché
n'a pas de direction (ADX faible) ou paraît essoufflé (RSI extrême).
"""

from __future__ import annotations

import pandas as pd

from forexbot.indicators import compute_indicators
from forexbot.models import TrendReport

MIN_BARS = 60
DIRECTION_THRESHOLD = 25
WEAK_ADX = 20.0
STRONG_ADX = 25.0
WEAK_ADX_FACTOR = 0.6
RSI_OVERBOUGHT = 75.0
RSI_OVERSOLD = 25.0
EXHAUSTION_PENALTY = 10
FLAT_SLOPE = 0.2
RAW_MAX = 90.0

UP = "HAUSSIER"
DOWN = "BAISSIER"
NEUTRAL = "NEUTRE"


class InsufficientDataError(ValueError):
    """Pas assez de bougies pour calculer une tendance fiable."""


def _vote(condition: bool, points: int, up_text: str, down_text: str) -> tuple[int, str]:
    return (points, up_text) if condition else (-points, down_text)


def score_row(row: pd.Series) -> tuple[int, tuple[str, ...]]:
    """Score et explications pour une ligne d'indicateurs."""
    votes = [
        _vote(row["ema_fast"] > row["ema_slow"], 25,
              "EMA20 au-dessus de l'EMA50", "EMA20 sous l'EMA50"),
        _vote(row["ema_slow"] > row["ema_long"], 20,
              "EMA50 au-dessus de l'EMA200 (fond haussier)", "EMA50 sous l'EMA200 (fond baissier)"),
        _vote(row["close"] > row["ema_slow"], 15,
              "prix au-dessus de l'EMA50", "prix sous l'EMA50"),
        _vote(row["macd_hist"] > 0, 15,
              "momentum MACD positif", "momentum MACD négatif"),
    ]
    slope = float(row["slope_atr"])
    if slope > FLAT_SLOPE:
        votes.append((15, "EMA50 orientée à la hausse"))
    elif slope < -FLAT_SLOPE:
        votes.append((-15, "EMA50 orientée à la baisse"))
    else:
        votes.append((0, "EMA50 presque plate"))

    score = sum(points for points, _ in votes) * 100.0 / RAW_MAX
    reasons = [text for _, text in votes]

    adx_value = float(row["adx"])
    if adx_value < WEAK_ADX:
        score *= WEAK_ADX_FACTOR
        reasons.append(f"marché sans tendance nette (ADX {adx_value:.0f})")
    elif adx_value >= STRONG_ADX:
        reasons.append(f"tendance solide (ADX {adx_value:.0f})")

    rsi_value = float(row["rsi"])
    if score > 0 and rsi_value > RSI_OVERBOUGHT:
        score -= EXHAUSTION_PENALTY
        reasons.append(f"RSI {rsi_value:.0f} : hausse essoufflée (surachat)")
    elif score < 0 and rsi_value < RSI_OVERSOLD:
        score += EXHAUSTION_PENALTY
        reasons.append(f"RSI {rsi_value:.0f} : baisse essoufflée (survente)")

    return int(round(max(-100.0, min(100.0, score)))), tuple(reasons)


def direction_of(score: int) -> str:
    if score >= DIRECTION_THRESHOLD:
        return UP
    if score <= -DIRECTION_THRESHOLD:
        return DOWN
    return NEUTRAL


def report_from_indicators(symbol: str, timeframe: str, indicators: pd.DataFrame, position: int) -> TrendReport:
    row = indicators.iloc[position]
    score, reasons = score_row(row)
    return TrendReport(
        symbol=symbol,
        timeframe=timeframe,
        as_of=pd.Timestamp(indicators.index[position]).isoformat(),
        last_price=float(row["close"]),
        direction=direction_of(score),
        score=score,
        rsi=round(float(row["rsi"]), 2),
        atr=float(row["atr"]),
        adx=round(float(row["adx"]), 2),
        ema_fast=float(row["ema_fast"]),
        ema_slow=float(row["ema_slow"]),
        ema_long=float(row["ema_long"]),
        reasons=reasons,
    )


def analyze_trend(symbol: str, candles: pd.DataFrame, timeframe: str) -> TrendReport:
    if len(candles) < MIN_BARS:
        raise InsufficientDataError(
            f"{symbol} : {len(candles)} bougies reçues, {MIN_BARS} minimum pour analyser la tendance"
        )
    indicators = compute_indicators(candles)
    return report_from_indicators(symbol, timeframe, indicators, len(indicators) - 1)
