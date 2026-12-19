"""Cycle d'analyse d'un profil : surveiller les positions, couper, chercher des entrées.

Le moteur est pur : il reçoit les bougies déjà téléchargées et renvoie un
nouveau profil + un rapport. Le même code sert au cycle en direct et au backtest.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

import pandas as pd

from forexbot.broker import close_position, open_position, update_position
from forexbot.entries import find_entry
from forexbot.exits import evaluate_exit
from forexbot.instruments import get_instrument
from forexbot.metrics import PortfolioSnapshot, portfolio_snapshot
from forexbot.models import (
    Alert,
    AlertLevel,
    ClosedTrade,
    EntrySignal,
    ExitAction,
    ExitDecision,
    Position,
    Profile,
    TrendReport,
)
from forexbot.risk import position_size
from forexbot.trend import analyze_trend


@dataclass(frozen=True)
class CycleReport:
    profile_id: str
    profile_name: str
    timeframe: str
    snapshot: PortfolioSnapshot
    trends: tuple[TrendReport, ...]
    decisions: tuple[ExitDecision, ...]
    opened: tuple[Position, ...]
    closed: tuple[ClosedTrade, ...]
    alerts: tuple[Alert, ...]
    errors: tuple[str, ...]


def to_utc(timestamp: str | pd.Timestamp) -> pd.Timestamp:
    ts = pd.Timestamp(timestamp)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def candles_after(candles: pd.DataFrame, timestamp: str) -> pd.DataFrame:
    index = candles.index
    if index.tz is None:
        index = index.tz_localize("UTC")
    return candles[index > to_utc(timestamp)]


def manage_position(
    profile: Profile, position: Position, candles: pd.DataFrame, trend: TrendReport,
    last_bar_complete: bool = False,
) -> tuple[Profile, ExitDecision, ClosedTrade | None]:
    """Applique la décision de sortie à une position et renvoie le nouveau profil.

    En direct, la dernière bougie est encore en formation : seules les bougies clôturées
    sont scannées et mémorisées, la bougie en cours le sera au cycle suivant une fois
    complète (ses mèches ne sont donc jamais ratées). Son cours actuel est contrôlé à part.
    """
    pending = candles_after(candles, position.last_checked_at)
    new_candles = pending if last_bar_complete else pending.iloc[:-1]
    decision = evaluate_exit(position, new_candles, trend, profile.risk)
    if decision.action is ExitAction.CLOSE and decision.exit_price is not None:
        new_profile, trade = close_position(profile, position.id, decision.exit_price, decision.reason, trend.as_of)
        return new_profile, decision, trade

    changes: dict[str, object] = {
        "last_checked_at": pd.Timestamp(new_candles.index[-1]).isoformat() if len(new_candles)
        else position.last_checked_at,
        "bars_held": position.bars_held + len(new_candles),
    }
    if decision.action is ExitAction.TRAIL and decision.new_stop is not None:
        changes["stop_loss"] = decision.new_stop
    return update_position(profile, position.id, **changes), decision, None


def try_entry(profile: Profile, trend: TrendReport) -> tuple[Profile, Position | None, EntrySignal | None]:
    """Ouvre une position simulée si le signal et le budget de risque le permettent."""
    if profile.has_position_on(trend.symbol) or len(profile.positions) >= profile.risk.max_open_positions:
        return profile, None, None
    signal = find_entry(trend, profile.risk)
    if signal is None:
        return profile, None, None
    lots = position_size(get_instrument(trend.symbol), signal.side, profile.balance,
                         profile.risk.risk_per_trade_pct, signal.entry_price, signal.stop_loss)
    if lots < 0.01:
        return profile, None, signal
    new_profile, position = open_position(profile, trend.symbol, signal.side, lots, signal.entry_price,
                                          signal.stop_loss, signal.take_profit, trend.as_of)
    new_profile = record_entry_context(new_profile, position.id, trend)
    return new_profile, new_profile.position_by_id(position.id), signal


def record_entry_context(profile: Profile, position_id: str, trend: TrendReport) -> Profile:
    """Mémorise l'état du marché à l'entrée, pour le journal de trades."""
    return update_position(profile, position_id, entry_score=trend.score, entry_rsi=trend.rsi, entry_adx=trend.adx)


def entries_blocked_by_drawdown(profile: Profile, prices: Mapping[str, float]) -> float | None:
    """Coupe-circuit : renvoie la baisse depuis le plus haut si elle interdit de nouvelles entrées."""
    drawdown = portfolio_snapshot(profile, prices).drawdown_pct
    return drawdown if drawdown >= profile.risk.max_drawdown_pct else None


def with_peak(profile: Profile, equity: float) -> Profile:
    return replace(profile, peak_equity=max(profile.peak_equity, profile.initial_balance, equity))


def _exit_alert(position: Position, decision: ExitDecision, trade: ClosedTrade | None) -> Alert | None:
    if trade is not None:
        verdict = "gain" if trade.pnl_usd >= 0 else "perte"
        return Alert(AlertLevel.URGENT, position.symbol,
                     f"COUPER {position.symbol} ({position.side.label}) : {decision.reason}. "
                     f"Résultat : {verdict} de {abs(trade.pnl_usd):.2f} $")
    if decision.action is ExitAction.TRAIL and decision.new_stop is not None:
        return Alert(AlertLevel.ATTENTION, position.symbol,
                     f"{position.symbol} : {decision.reason} (nouveau stop {decision.new_stop:.5f})")
    return None


def _entry_alert(position: Position, signal: EntrySignal) -> Alert:
    return Alert(AlertLevel.INFO, position.symbol,
                 f"Position simulée ouverte : {position.side.label} {position.lots} lot {position.symbol} "
                 f"à {position.entry_price:.5f}, stop {position.stop_loss:.5f}, objectif {position.take_profit:.5f} "
                 f"({signal.reasons[0]})")


def run_profile_cycle(
    profile: Profile,
    candles_by_symbol: Mapping[str, pd.DataFrame],
    timeframe: str,
    data_errors: Mapping[str, str] | None = None,
) -> tuple[Profile, CycleReport]:
    errors = [f"{symbol} : {message}" for symbol, message in (data_errors or {}).items()]
    trends: dict[str, TrendReport] = {}
    for symbol, candles in candles_by_symbol.items():
        try:
            trends[symbol] = analyze_trend(symbol, candles, timeframe)
        except ValueError as exc:
            errors.append(str(exc))

    alerts: list[Alert] = []
    decisions: list[ExitDecision] = []
    closed: list[ClosedTrade] = []
    current = profile
    for position in profile.positions:
        trend = trends.get(position.symbol)
        if trend is None:
            alerts.append(Alert(AlertLevel.ATTENTION, position.symbol,
                                f"{position.symbol} : données indisponibles, position non surveillée ce cycle"))
            continue
        current, decision, trade = manage_position(current, position, candles_by_symbol[position.symbol], trend)
        decisions.append(decision)
        if trade is not None:
            closed.append(trade)
        alert = _exit_alert(position, decision, trade)
        if alert is not None:
            alerts.append(alert)

    prices = {symbol: trend.last_price for symbol, trend in trends.items()}
    opened: list[Position] = []
    drawdown = entries_blocked_by_drawdown(current, prices)
    if drawdown is not None:
        alerts.append(Alert(AlertLevel.URGENT, "*",
                            f"Baisse de {drawdown:.1f} % depuis le plus haut : nouvelles entrées suspendues"))
    else:
        for symbol in current.watchlist:
            if symbol not in trends:
                continue
            try:
                current, position, signal = try_entry(current, trends[symbol])
            except ValueError as exc:
                errors.append(f"{symbol} : entrée impossible ({exc})")
                continue
            if position is not None and signal is not None:
                opened.append(position)
                alerts.append(_entry_alert(position, signal))

    snapshot = portfolio_snapshot(current, prices)
    current = with_peak(current, snapshot.equity)
    report = CycleReport(
        profile_id=current.id, profile_name=current.name, timeframe=timeframe, snapshot=snapshot,
        trends=tuple(trends[s] for s in sorted(trends)), decisions=tuple(decisions), opened=tuple(opened),
        closed=tuple(closed), alerts=tuple(alerts), errors=tuple(errors),
    )
    return current, report
