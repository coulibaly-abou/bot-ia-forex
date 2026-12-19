"""Courtier fictif (paper trading) : chaque opération renvoie un nouveau profil.

Aucun ordre réel n'est jamais envoyé : le bot travaille uniquement en simulation.
"""

from __future__ import annotations

import uuid
from dataclasses import replace

from forexbot.instruments import get_instrument, pnl_usd
from forexbot.models import ClosedTrade, Position, Profile, Side
from forexbot.risk import MAX_LOTS


class BrokerError(ValueError):
    """Opération refusée par le courtier fictif."""


def _check_levels(side: Side, entry: float, stop: float, target: float) -> None:
    if entry <= 0 or stop <= 0 or target <= 0:
        raise BrokerError("Les prix doivent être strictement positifs")
    if side.sign * (entry - stop) <= 0:
        raise BrokerError(f"Pour un(e) {side.label}, le stop-loss doit être du côté de la perte")
    if side.sign * (target - entry) <= 0:
        raise BrokerError(f"Pour un(e) {side.label}, l'objectif doit être du côté du gain")


def open_position(
    profile: Profile,
    symbol: str,
    side: Side,
    lots: float,
    entry: float,
    stop: float,
    target: float,
    opened_at: str,
) -> tuple[Profile, Position]:
    instrument = get_instrument(symbol)
    if not 0.01 <= lots <= MAX_LOTS:
        raise BrokerError(f"Taille de position invalide : {lots} lot(s) (de 0,01 à {MAX_LOTS:g})")
    _check_levels(side, entry, stop, target)
    if len(profile.positions) >= profile.risk.max_open_positions:
        raise BrokerError(f"Nombre maximal de positions atteint ({profile.risk.max_open_positions})")
    if profile.has_position_on(instrument.symbol):
        raise BrokerError(f"Une position est déjà ouverte sur {instrument.symbol}")

    position = Position(
        id=f"{instrument.symbol}-{uuid.uuid4().hex[:8]}",
        symbol=instrument.symbol,
        side=side,
        lots=round(lots, 2),
        entry_price=entry,
        stop_loss=stop,
        take_profit=target,
        initial_stop=stop,
        opened_at=opened_at,
        last_checked_at=opened_at,
    )
    return replace(profile, positions=profile.positions + (position,)), position


def close_position(
    profile: Profile,
    position_id: str,
    exit_price: float,
    reason: str,
    closed_at: str,
) -> tuple[Profile, ClosedTrade]:
    if exit_price <= 0:
        raise BrokerError("Le prix de sortie doit être strictement positif")
    position = profile.position_by_id(position_id)
    pnl = pnl_usd(get_instrument(position.symbol), position.side, position.entry_price, exit_price, position.lots)
    trade = ClosedTrade(position, exit_price, closed_at, round(pnl, 2), reason)
    remaining = tuple(p for p in profile.positions if p.id != position_id)
    new_profile = replace(
        profile,
        positions=remaining,
        history=profile.history + (trade,),
        balance=round(profile.balance + trade.pnl_usd, 2),
    )
    return new_profile, trade


def update_position(profile: Profile, position_id: str, **changes: object) -> Profile:
    """Remplace une position par une copie modifiée (stop suiveur, date du dernier contrôle...)."""
    profile.position_by_id(position_id)
    positions = tuple(replace(p, **changes) if p.id == position_id else p for p in profile.positions)
    return replace(profile, positions=positions)


def drop_position(profile: Profile, position_id: str) -> Profile:
    """Retire une position sans l'inscrire à l'historique (ordre refusé par le courtier)."""
    profile.position_by_id(position_id)
    return replace(profile, positions=tuple(p for p in profile.positions if p.id != position_id))
