"""Décider quand couper une position.

Règles, de la plus prioritaire à la moins prioritaire :
1. stop-loss ou objectif touché par une bougie depuis le dernier contrôle ;
2. retournement de tendance contre la position ;
3. gain confortable et marché essoufflé (RSI extrême) : on encaisse ;
4. position qui stagne trop longtemps sans gagner ;
5. sinon, stop suiveur : protéger le gain dès 1 R (seuil de rentabilité puis ATR).
"""

from __future__ import annotations

import pandas as pd

from forexbot.models import ExitAction, ExitDecision, Position, RiskSettings, Side, TrendReport

TRAIL_START_R = 1.0
TAKE_PROFIT_EXHAUSTION_R = 1.5
STAGNATION_MAX_R = 0.5
RSI_EXIT_HIGH = 75.0
RSI_EXIT_LOW = 25.0
PRICE_EPSILON = 1e-9


def _scan_candles(position: Position, candles: pd.DataFrame) -> tuple[float, str] | None:
    """Premier stop ou objectif touché. Si les deux le sont dans la même bougie, on retient le stop."""
    is_buy = position.side is Side.BUY
    for bar in candles.itertuples(index=False):
        stop_hit = bar.low <= position.stop_loss if is_buy else bar.high >= position.stop_loss
        if stop_hit:
            fill = min(bar.open, position.stop_loss) if is_buy else max(bar.open, position.stop_loss)
            kind = "stop suiveur" if position.stop_loss != position.initial_stop else "stop-loss"
            return fill, f"{kind} touché à {fill:.5f}"
        target_hit = bar.high >= position.take_profit if is_buy else bar.low <= position.take_profit
        if target_hit:
            fill = max(bar.open, position.take_profit) if is_buy else min(bar.open, position.take_profit)
            return fill, f"objectif atteint à {fill:.5f}"
    return None


def profit_in_r(position: Position, price: float) -> float:
    if position.initial_risk == 0:
        return 0.0
    return (price - position.entry_price) * position.side.sign / position.initial_risk


def _close(position: Position, price: float, reason: str) -> ExitDecision:
    return ExitDecision(position.id, position.symbol, ExitAction.CLOSE, reason, exit_price=price)


def _trailing_stop(position: Position, price: float, atr_value: float, risk: RiskSettings) -> float | None:
    sign = position.side.sign
    candidate = price - sign * risk.trailing_atr_mult * atr_value
    breakeven = position.entry_price
    candidate = max(candidate, breakeven) if sign > 0 else min(candidate, breakeven)
    improves = sign * (candidate - position.stop_loss) > PRICE_EPSILON
    below_price = sign * (price - candidate) > PRICE_EPSILON
    return candidate if improves and below_price else None


def evaluate_exit(
    position: Position,
    new_candles: pd.DataFrame,
    trend: TrendReport,
    risk: RiskSettings,
) -> ExitDecision:
    """Décision pour une position, à partir des bougies apparues depuis le dernier contrôle."""
    hit = _scan_candles(position, new_candles)
    if hit is not None:
        return _close(position, hit[0], hit[1])

    price = trend.last_price
    sign = position.side.sign
    # La bougie en cours n'est jamais « nouvelle » : on compare donc aussi le cours actuel.
    if sign * (price - position.stop_loss) <= 0:
        return _close(position, price, f"stop {position.stop_loss:.5f} franchi (cours actuel {price:.5f})")
    if sign * (price - position.take_profit) >= 0:
        return _close(position, price, f"objectif {position.take_profit:.5f} dépassé (cours actuel {price:.5f})")

    gain_r = profit_in_r(position, price)
    oriented_score = trend.score * position.side.sign
    if oriented_score <= -risk.min_trend_score:
        return _close(position, price, f"retournement : tendance {trend.direction} (score {trend.score})")

    exhausted = trend.rsi > RSI_EXIT_HIGH if position.side is Side.BUY else trend.rsi < RSI_EXIT_LOW
    if gain_r >= TAKE_PROFIT_EXHAUSTION_R and exhausted:
        reason = f"gain de {gain_r:.1f} R et marché essoufflé (RSI {trend.rsi:.0f}) : on encaisse"
        return _close(position, price, reason)

    bars = position.bars_held + len(new_candles)
    if risk.max_holding_bars and bars >= risk.max_holding_bars and gain_r < STAGNATION_MAX_R:
        return _close(position, price, f"position qui stagne depuis {bars} bougies ({gain_r:+.1f} R)")

    if gain_r >= TRAIL_START_R:
        new_stop = _trailing_stop(position, price, trend.atr, risk)
        if new_stop is not None:
            return ExitDecision(
                position.id, position.symbol, ExitAction.TRAIL,
                f"gain de {gain_r:.1f} R : stop remonté pour protéger le gain", new_stop=new_stop,
            )

    reason = f"on garde ({gain_r:+.1f} R, score {trend.score})"
    return ExitDecision(position.id, position.symbol, ExitAction.HOLD, reason)
