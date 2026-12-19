"""Mesures de performance d'un portefeuille et d'une liste de trades."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from forexbot.instruments import get_instrument, pnl_usd
from forexbot.models import ClosedTrade, Position, Profile


@dataclass(frozen=True)
class TradeStats:
    trades: int
    wins: int
    win_rate_pct: float
    profit_factor: float | None
    total_pnl_usd: float
    best_trade_usd: float
    worst_trade_usd: float
    expectancy_usd: float = 0.0
    avg_r: float | None = None


@dataclass(frozen=True)
class OpenPositionView:
    id: str
    symbol: str
    side: str
    lots: float
    entry_price: float
    current_price: float | None
    stop_loss: float
    take_profit: float
    unrealized_usd: float | None


@dataclass(frozen=True)
class PortfolioSnapshot:
    balance: float
    equity: float
    unrealized_usd: float
    return_pct: float
    drawdown_pct: float
    open_positions: tuple[OpenPositionView, ...]
    stats: TradeStats


def risk_usd(position: Position) -> float:
    """Perte en USD si le stop initial avait été touché (1 R)."""
    instrument = get_instrument(position.symbol)
    return abs(pnl_usd(instrument, position.side, position.entry_price, position.initial_stop, position.lots))


def r_multiple(trade: ClosedTrade) -> float | None:
    """Résultat exprimé en multiples du risque pris : +2 R = gagné deux fois la mise risquée."""
    risk = risk_usd(trade.position)
    return trade.pnl_usd / risk if risk > 0 else None


def trade_stats(history: Iterable[ClosedTrade]) -> TradeStats:
    trades = list(history)
    pnls = [t.pnl_usd for t in trades]
    if not pnls:
        return TradeStats(0, 0, 0.0, None, 0.0, 0.0, 0.0)
    r_values = [r for r in (r_multiple(t) for t in trades) if r is not None]
    gains = sum(p for p in pnls if p > 0)
    losses = -sum(p for p in pnls if p < 0)
    wins = sum(1 for p in pnls if p > 0)
    return TradeStats(
        trades=len(pnls),
        wins=wins,
        win_rate_pct=round(100.0 * wins / len(pnls), 1),
        profit_factor=round(gains / losses, 2) if losses > 0 else None,
        total_pnl_usd=round(sum(pnls), 2),
        best_trade_usd=round(max(pnls), 2),
        worst_trade_usd=round(min(pnls), 2),
        expectancy_usd=round(sum(pnls) / len(pnls), 2),
        avg_r=round(sum(r_values) / len(r_values), 3) if r_values else None,
    )


def max_drawdown_pct(equity_curve: Iterable[float]) -> float:
    peak = None
    worst = 0.0
    for value in equity_curve:
        peak = value if peak is None else max(peak, value)
        if peak > 0:
            worst = max(worst, (peak - value) / peak * 100.0)
    return round(worst, 2)


def portfolio_snapshot(profile: Profile, prices: Mapping[str, float]) -> PortfolioSnapshot:
    """Photo du portefeuille aux prix fournis (une position sans prix n'entre pas dans l'équité)."""
    views = []
    unrealized_total = 0.0
    for p in profile.positions:
        price = prices.get(p.symbol)
        unrealized = None
        if price is not None:
            unrealized = round(pnl_usd(get_instrument(p.symbol), p.side, p.entry_price, price, p.lots), 2)
            unrealized_total += unrealized
        views.append(OpenPositionView(p.id, p.symbol, p.side.value, p.lots, p.entry_price, price,
                                      p.stop_loss, p.take_profit, unrealized))
    equity = round(profile.balance + unrealized_total, 2)
    peak = max(profile.peak_equity, profile.initial_balance, equity)
    return PortfolioSnapshot(
        balance=round(profile.balance, 2),
        equity=equity,
        unrealized_usd=round(unrealized_total, 2),
        return_pct=round((equity / profile.initial_balance - 1.0) * 100.0, 2),
        drawdown_pct=round((peak - equity) / peak * 100.0, 2),
        open_positions=tuple(views),
        stats=trade_stats(profile.history),
    )
