"""Instruments Forex pris en charge et calcul des gains/pertes en dollars.

Les spreads « typiques » (en pips) sont des ordres de grandeur de compte standard,
utilisés pour rendre le backtest réaliste ; ils varient selon le courtier et l'heure.

Seules les paires dont le dollar est la devise de base ou de cotation sont
acceptées : le P&L se convertit alors exactement en USD sans autre cours.
"""

from __future__ import annotations

from dataclasses import dataclass

from forexbot.models import Side

ACCOUNT_CURRENCY = "USD"
LOT_STEP = 0.01


class UnknownInstrumentError(ValueError):
    """Symbole absent de la liste des instruments pris en charge."""


@dataclass(frozen=True)
class Instrument:
    symbol: str
    base_ccy: str
    quote_ccy: str
    pip_size: float
    contract_size: float
    yahoo_ticker: str
    typical_spread_pips: float = 1.0

    @property
    def spread_price(self) -> float:
        return self.typical_spread_pips * self.pip_size


INSTRUMENTS: dict[str, Instrument] = {
    inst.symbol: inst
    for inst in (
        Instrument("EURUSD", "EUR", "USD", 0.0001, 100_000, "EURUSD=X", 1.0),
        Instrument("GBPUSD", "GBP", "USD", 0.0001, 100_000, "GBPUSD=X", 1.5),
        Instrument("AUDUSD", "AUD", "USD", 0.0001, 100_000, "AUDUSD=X", 1.4),
        Instrument("NZDUSD", "NZD", "USD", 0.0001, 100_000, "NZDUSD=X", 1.8),
        Instrument("USDJPY", "USD", "JPY", 0.01, 100_000, "JPY=X", 1.2),
        Instrument("USDCHF", "USD", "CHF", 0.0001, 100_000, "CHF=X", 1.6),
        Instrument("USDCAD", "USD", "CAD", 0.0001, 100_000, "CAD=X", 1.8),
        Instrument("XAUUSD", "XAU", "USD", 0.01, 100, "GC=F", 30.0),
    )
}


def get_instrument(symbol: str) -> Instrument:
    key = symbol.strip().upper()
    if key not in INSTRUMENTS:
        supported = ", ".join(sorted(INSTRUMENTS))
        raise UnknownInstrumentError(f"Instrument inconnu : {symbol!r}. Disponibles : {supported}")
    return INSTRUMENTS[key]


def pnl_usd(instrument: Instrument, side: Side, entry: float, exit_price: float, lots: float) -> float:
    """Gain (positif) ou perte (négatif) en USD d'une position fermée à exit_price."""
    direction = 1.0 if side is Side.BUY else -1.0
    pnl_quote = (exit_price - entry) * direction * instrument.contract_size * lots
    if instrument.quote_ccy == ACCOUNT_CURRENCY:
        return pnl_quote
    if instrument.base_ccy == ACCOUNT_CURRENCY:
        if exit_price <= 0:
            raise ValueError("Le prix de sortie doit être strictement positif")
        return pnl_quote / exit_price
    raise UnknownInstrumentError(f"{instrument.symbol} : conversion en USD impossible")


def price_to_pips(instrument: Instrument, distance: float) -> float:
    return distance / instrument.pip_size
