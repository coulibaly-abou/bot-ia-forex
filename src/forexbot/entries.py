"""Signal d'entrée : suivre une tendance nette, sans courir après le prix."""

from __future__ import annotations

from forexbot.models import EntrySignal, RiskSettings, Side, TrendReport
from forexbot.risk import initial_stops

MIN_ENTRY_ADX = 20.0
MAX_CHASE_ATR = 1.0
BUY_RSI_RANGE = (40.0, 68.0)
SELL_RSI_RANGE = (32.0, 60.0)


def find_entry(trend: TrendReport, risk: RiskSettings) -> EntrySignal | None:
    """Renvoie un signal si la tendance est forte et le prix proche de sa moyenne, sinon None."""
    if abs(trend.score) < risk.min_trend_score or trend.adx < MIN_ENTRY_ADX or trend.atr <= 0:
        return None

    side = Side.BUY if trend.score > 0 else Side.SELL
    price = trend.last_price
    low, high = BUY_RSI_RANGE if side is Side.BUY else SELL_RSI_RANGE
    on_right_side = side.sign * (price - trend.ema_slow) > 0
    distance_atr = side.sign * (price - trend.ema_fast) / trend.atr
    if not (low <= trend.rsi <= high and on_right_side and distance_atr <= MAX_CHASE_ATR):
        return None

    stop, target = initial_stops(side, price, trend.atr, risk)
    reasons = (
        f"tendance {trend.direction} (score {trend.score}, ADX {trend.adx:.0f})",
        f"prix à {distance_atr:.1f} ATR de l'EMA20 : pas d'achat au plus haut" if side is Side.BUY
        else f"prix à {distance_atr:.1f} ATR de l'EMA20 : pas de vente au plus bas",
        f"RSI {trend.rsi:.0f} dans la zone saine",
    ) + trend.reasons
    return EntrySignal(trend.symbol, side, price, stop, target, trend.score, reasons)
