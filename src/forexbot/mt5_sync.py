"""Synchronise un profil « mt5_demo » avec le compte démo MetaTrader 5.

Avant le cycle : les positions que MT5 a déjà fermées (stop ou objectif touché côté
serveur) sont fermées dans le profil au prix réel de sortie.
Après le cycle : les décisions du moteur sont envoyées à MT5 (ouvertures, coupures,
stops remontés). Un ordre refusé n'arrête pas le cycle : il devient une alerte.
"""

from __future__ import annotations

import logging
from dataclasses import replace

from forexbot.broker import close_position, drop_position, update_position
from forexbot.engine import CycleReport
from forexbot.metrics import portfolio_snapshot
from forexbot.models import Alert, AlertLevel, ExitAction, Position, Profile
from forexbot.mt5_broker import Mt5BrokerError, TradingBroker

logger = logging.getLogger(__name__)


def reconcile_before_cycle(profile: Profile, broker: TradingBroker, now: str) -> tuple[Profile, list[Alert]]:
    """Ferme dans le profil les positions déjà fermées dans MT5."""
    tracked = [p for p in profile.positions if p.broker_ticket is not None]
    if not tracked:
        return profile, []
    open_tickets = broker.open_tickets()
    alerts: list[Alert] = []
    for position in tracked:
        if position.broker_ticket in open_tickets:
            continue
        price = broker.closed_price(position.broker_ticket)
        if price is None:
            alerts.append(Alert(AlertLevel.ATTENTION, position.symbol,
                                f"{position.symbol} : ticket MT5 {position.broker_ticket} introuvable, "
                                "position laissée en l'état"))
            continue
        profile, trade = close_position(profile, position.id, price, "fermée par MT5 (stop ou objectif)", now)
        alerts.append(Alert(AlertLevel.URGENT, position.symbol,
                            f"MT5 a fermé {position.symbol} à {price:.5f} : "
                            f"{'gain' if trade.pnl_usd >= 0 else 'perte'} de {abs(trade.pnl_usd):.2f} $"))
    return profile, alerts


def send_opening(profile: Profile, position: Position, broker: TradingBroker) -> tuple[Profile, Alert]:
    """Envoie une ouverture à MT5 ; en cas de refus, la position est retirée du profil."""
    try:
        result = broker.open_market(position.symbol, position.side, position.lots,
                                    position.stop_loss, position.take_profit)
    except Mt5BrokerError as exc:
        return drop_position(profile, position.id), Alert(
            AlertLevel.URGENT, position.symbol, f"Ordre MT5 non passé, position annulée : {exc}")
    updated = update_position(profile, position.id, broker_ticket=result.ticket,
                              entry_price=result.price, lots=result.volume)
    return updated, Alert(AlertLevel.INFO, position.symbol,
                          f"MT5 démo : {position.side.label} {result.volume} lot {position.symbol} "
                          f"exécuté à {result.price:.5f} (ticket {result.ticket})")


def apply_after_cycle(
    profile: Profile, report: CycleReport, broker: TradingBroker,
) -> tuple[Profile, CycleReport]:
    alerts: list[Alert] = []
    for trade in report.closed:
        ticket = trade.position.broker_ticket
        if ticket is None:
            continue
        try:
            price = broker.close(ticket)
            if price is not None:
                alerts.append(Alert(AlertLevel.INFO, trade.position.symbol,
                                    f"MT5 démo : ticket {ticket} fermé à {price:.5f}"))
        except Mt5BrokerError as exc:
            alerts.append(Alert(AlertLevel.URGENT, trade.position.symbol,
                                f"COUPE À LA MAIN dans MT5 le ticket {ticket} : {exc}"))

    trailed = {d.position_id for d in report.decisions if d.action is ExitAction.TRAIL}
    for position in profile.positions:
        if position.id in trailed and position.broker_ticket is not None:
            try:
                broker.modify_stops(position.broker_ticket, position.stop_loss, position.take_profit)
            except Mt5BrokerError as exc:
                alerts.append(Alert(AlertLevel.ATTENTION, position.symbol,
                                    f"Stop MT5 non modifié (ticket {position.broker_ticket}) : {exc}"))

    executed: list[Position] = []
    for opened in report.opened:
        profile, alert = send_opening(profile, opened, broker)
        alerts.append(alert)
        if any(p.id == opened.id for p in profile.positions):
            executed.append(profile.position_by_id(opened.id))

    prices = {t.symbol: t.last_price for t in report.trends}
    return profile, replace(report, alerts=report.alerts + tuple(alerts), opened=tuple(executed),
                            snapshot=portfolio_snapshot(profile, prices))
