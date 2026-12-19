"""Rapport de performance et journal des trades d'un profil.

But : savoir si le bot vaut quelque chose, avec des chiffres qui ne mentent pas :
espérance en R, facteur de profit, baisse maximale, résultats par paire et par
type de sortie, et un avertissement tant que l'échantillon est trop petit.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from forexbot.metrics import TradeStats, max_drawdown_pct, r_multiple, risk_usd, trade_stats
from forexbot.models import ClosedTrade, Profile

MIN_TRADES_INDICATIVE = 30
MIN_TRADES_RELIABLE = 100

# Ordre important : « stop suiveur » avant « stop ».
EXIT_CATEGORIES = (  # ordre important : le premier mot-clé trouvé gagne
    ("MT5", "fermée par MT5"),
    ("stop suiveur", "stop suiveur"),
    ("stop", "stop-loss"),
    ("objectif", "objectif atteint"),
    ("retournement", "retournement de tendance"),
    ("encaisse", "prise de bénéfices (essoufflement)"),
    ("stagne", "position qui stagne"),
    ("fin de backtest", "fin de backtest"),
)


@dataclass(frozen=True)
class PerformanceReport:
    profile_id: str
    profile_name: str
    mt5_demo: bool
    initial_balance: float
    balance: float
    return_pct: float
    max_drawdown_pct: float
    stats: TradeStats
    by_symbol: dict[str, TradeStats]
    by_exit: dict[str, TradeStats]
    first_trade_at: str | None
    last_trade_at: str | None
    reliability: str


def exit_category(reason: str) -> str:
    lowered = reason.lower()
    for keyword, label in EXIT_CATEGORIES:
        if keyword.lower() in lowered:
            return label
    return "autre"


def reliability_message(trades: int) -> str:
    if trades == 0:
        return "Aucun trade clôturé : rien à mesurer pour l'instant."
    if trades < MIN_TRADES_INDICATIVE:
        return (f"{trades} trade(s) seulement : beaucoup trop peu pour conclure, "
                "le hasard domine encore (il en faut au moins 100).")
    if trades < MIN_TRADES_RELIABLE:
        return f"{trades} trades : tendance indicative, à confirmer (100 trades pour une mesure fiable)."
    return f"{trades} trades : échantillon suffisant pour une mesure fiable."


def _grouped(history: tuple[ClosedTrade, ...], key: str) -> dict[str, TradeStats]:
    groups: dict[str, list[ClosedTrade]] = defaultdict(list)
    for trade in history:
        name = trade.position.symbol if key == "symbol" else exit_category(trade.reason)
        groups[name].append(trade)
    return {name: trade_stats(trades) for name, trades in sorted(groups.items())}


def realized_equity_curve(profile: Profile) -> list[float]:
    """Capital après chaque trade clôturé, dans l'ordre de clôture."""
    curve = [profile.initial_balance]
    for trade in sorted(profile.history, key=lambda t: t.closed_at):
        curve.append(curve[-1] + trade.pnl_usd)
    return curve


def performance_report(profile: Profile) -> PerformanceReport:
    history = profile.history
    closes = sorted(t.closed_at for t in history)
    return PerformanceReport(
        profile_id=profile.id,
        profile_name=profile.name,
        mt5_demo=profile.mt5_demo,
        initial_balance=profile.initial_balance,
        balance=round(profile.balance, 2),
        return_pct=round((profile.balance / profile.initial_balance - 1.0) * 100.0, 2),
        max_drawdown_pct=max_drawdown_pct(realized_equity_curve(profile)),
        stats=trade_stats(history),
        by_symbol=_grouped(history, "symbol"),
        by_exit=_grouped(history, "exit"),
        first_trade_at=closes[0] if closes else None,
        last_trade_at=closes[-1] if closes else None,
        reliability=reliability_message(len(history)),
    )


JOURNAL_COLUMNS = (
    "position_id", "symbole", "sens", "lots", "ouverture", "cloture", "prix_entree", "prix_sortie",
    "stop_initial", "objectif", "risque_usd", "resultat_usd", "resultat_r", "bougies", "type_sortie",
    "raison_sortie", "score_entree", "rsi_entree", "adx_entree", "ticket_mt5",
)


def journal_rows(profile: Profile) -> list[dict[str, object]]:
    """Une ligne par trade clôturé, avec le contexte de marché à l'entrée."""
    rows = []
    for trade in sorted(profile.history, key=lambda t: t.closed_at):
        p = trade.position
        r_value = r_multiple(trade)
        rows.append({
            "position_id": p.id, "symbole": p.symbol, "sens": p.side.value, "lots": p.lots,
            "ouverture": p.opened_at, "cloture": trade.closed_at,
            "prix_entree": p.entry_price, "prix_sortie": trade.exit_price,
            "stop_initial": p.initial_stop, "objectif": p.take_profit,
            "risque_usd": round(risk_usd(p), 2), "resultat_usd": trade.pnl_usd,
            "resultat_r": round(r_value, 3) if r_value is not None else None,
            "bougies": p.bars_held, "type_sortie": exit_category(trade.reason), "raison_sortie": trade.reason,
            "score_entree": p.entry_score, "rsi_entree": p.entry_rsi, "adx_entree": p.entry_adx,
            "ticket_mt5": p.broker_ticket,
        })
    return rows
