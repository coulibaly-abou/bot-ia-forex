"""Gestion du risque : stops initiaux et taille de position."""

from __future__ import annotations

import math

from forexbot.instruments import LOT_STEP, Instrument, pnl_usd
from forexbot.models import RiskSettings, Side

MAX_LOTS = 50.0


def initial_stops(side: Side, entry: float, atr_value: float, risk: RiskSettings) -> tuple[float, float]:
    """Stop-loss à k x ATR de l'entrée et objectif à reward_risk fois cette distance."""
    if atr_value <= 0 or not math.isfinite(atr_value):
        raise ValueError("L'ATR doit être strictement positif pour placer un stop")
    distance = risk.atr_stop_mult * atr_value
    stop = entry - side.sign * distance
    target = entry + side.sign * distance * risk.reward_risk
    if stop <= 0:
        raise ValueError("Stop-loss négatif : ATR trop grand par rapport au prix")
    return stop, target


def position_size(
    instrument: Instrument,
    side: Side,
    balance: float,
    risk_pct: float,
    entry: float,
    stop: float,
) -> float:
    """Nombre de lots pour perdre au plus risk_pct % du solde si le stop est touché.

    Arrondi vers le bas au pas de 0,01 lot ; renvoie 0 si même 0,01 lot
    dépasserait le risque autorisé.
    """
    if balance <= 0:
        return 0.0
    loss_per_lot = abs(pnl_usd(instrument, side, entry, stop, 1.0))
    if loss_per_lot == 0:
        raise ValueError("Le stop ne peut pas être égal au prix d'entrée")
    budget = balance * risk_pct / 100.0
    steps = math.floor(budget / loss_per_lot / LOT_STEP + 1e-9)
    return round(min(steps * LOT_STEP, MAX_LOTS), 2)
