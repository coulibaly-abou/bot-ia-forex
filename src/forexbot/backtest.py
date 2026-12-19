"""Backtest : rejouer la stratégie bougie par bougie sur l'historique d'un instrument.

Il réutilise exactement les fonctions du cycle en direct (entrées, sorties,
courtier fictif) : ce qui est mesuré ici est ce que le bot fait en simulation.
Par défaut, chaque entrée paie le spread typique de la paire (prix d'entrée dégradé),
ce qui couvre l'aller-retour. Le swap (frais de nuit) n'est pas modélisé.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from forexbot.broker import close_position, update_position
from forexbot.engine import entries_blocked_by_drawdown, manage_position, try_entry, with_peak
from forexbot.indicators import compute_indicators
from forexbot.instruments import get_instrument
from forexbot.metrics import TradeStats, max_drawdown_pct, portfolio_snapshot, trade_stats
from forexbot.models import ClosedTrade, Profile, RiskSettings
from forexbot.trend import InsufficientDataError, report_from_indicators

WARMUP_BARS = 200
MIN_TEST_BARS = 50


@dataclass(frozen=True)
class BacktestResult:
    symbol: str
    timeframe: str
    bars_tested: int
    initial_balance: float
    final_balance: float
    return_pct: float
    max_drawdown_pct: float
    costs_included: bool
    stats: TradeStats
    trades: tuple[ClosedTrade, ...]
    equity_curve: tuple[float, ...]


def run_backtest(
    symbol: str,
    candles: pd.DataFrame,
    timeframe: str,
    risk: RiskSettings | None = None,
    initial_balance: float = 10_000.0,
    include_costs: bool = True,
) -> BacktestResult:
    instrument = get_instrument(symbol)
    if initial_balance <= 0:
        raise ValueError("Le capital initial doit être strictement positif")
    if len(candles) < WARMUP_BARS + MIN_TEST_BARS:
        raise InsufficientDataError(
            f"Backtest : {WARMUP_BARS + MIN_TEST_BARS} bougies minimum, {len(candles)} reçues"
        )

    indicators = compute_indicators(candles)
    profile = Profile("backtest", "Backtest", initial_balance, initial_balance,
                      (instrument.symbol,), risk or RiskSettings())
    equity_curve: list[float] = []
    last_trend = None
    for i in range(WARMUP_BARS, len(candles)):
        last_trend = report_from_indicators(instrument.symbol, timeframe, indicators, i)
        bar = candles.iloc[i:i + 1]
        prices = {instrument.symbol: last_trend.last_price}
        closed_this_bar = False
        for position in profile.positions:
            profile, _, trade = manage_position(profile, position, bar, last_trend, last_bar_complete=True)
            closed_this_bar = closed_this_bar or trade is not None
        # Pas de nouvelle entrée sur la bougie d'une sortie, ni pendant le coupe-circuit de drawdown.
        if not closed_this_bar and entries_blocked_by_drawdown(profile, prices) is None:
            profile, opened, _ = try_entry(profile, last_trend)
            if opened is not None and include_costs:
                worse_entry = opened.entry_price + opened.side.sign * instrument.spread_price
                profile = update_position(profile, opened.id, entry_price=worse_entry)
        equity = portfolio_snapshot(profile, prices).equity
        profile = with_peak(profile, equity)
        equity_curve.append(equity)

    if last_trend is not None:
        for position in profile.positions:
            profile, _ = close_position(profile, position.id, last_trend.last_price,
                                        "clôture en fin de backtest", last_trend.as_of)

    return BacktestResult(
        symbol=instrument.symbol,
        timeframe=timeframe,
        bars_tested=len(candles) - WARMUP_BARS,
        initial_balance=initial_balance,
        final_balance=profile.balance,
        return_pct=round((profile.balance / initial_balance - 1.0) * 100.0, 2),
        max_drawdown_pct=max_drawdown_pct([initial_balance, *equity_curve, profile.balance]),
        costs_included=include_costs,
        stats=trade_stats(profile.history),
        trades=profile.history,
        equity_curve=tuple(equity_curve),
    )
