"""Ordres sur un compte DÉMO MetaTrader 5, via le terminal ouvert sur ce PC.

Garde-fou : chaque connexion vérifie le type de compte. Si le terminal est connecté
à un compte réel (ou de concours), le bot refuse tout ordre. Le mot de passe n'est
jamais manipulé par le bot : il réutilise la session ouverte dans le terminal.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from forexbot.instruments import get_instrument
from forexbot.models import Side

logger = logging.getLogger(__name__)

MAGIC_NUMBER = 20261219
ORDER_COMMENT = "forexbot-demo"
DEFAULT_DEVIATION_POINTS = 20
# Bits de symbol_info().filling_mode (absents du paquet Python MetaTrader5).
SYMBOL_FILLING_FOK = 1
SYMBOL_FILLING_IOC = 2


class Mt5BrokerError(RuntimeError):
    """Ordre ou connexion MT5 impossible."""


class RealAccountRefusedError(Mt5BrokerError):
    """Le terminal est connecté à un compte qui n'est pas un compte démo."""


@dataclass(frozen=True)
class OrderResult:
    ticket: int
    price: float
    volume: float


@dataclass(frozen=True)
class AccountView:
    login: int
    server: str
    currency: str
    balance: float
    equity: float
    is_demo: bool


class TradingBroker(Protocol):
    def account(self) -> AccountView: ...
    def open_tickets(self) -> set[int]: ...
    def closed_price(self, ticket: int) -> float | None: ...
    def open_market(self, symbol: str, side: Side, lots: float, stop: float, target: float) -> OrderResult: ...
    def close(self, ticket: int) -> float | None: ...
    def modify_stops(self, ticket: int, stop: float, target: float) -> None: ...


def parse_symbol_map(raw: str | None) -> dict[str, str]:
    """« XAUUSD=GOLD;EURUSD=EURUSD.m » -> {"XAUUSD": "GOLD", "EURUSD": "EURUSD.m"}."""
    mapping: dict[str, str] = {}
    for part in (raw or "").replace(",", ";").split(";"):
        if not part.strip():
            continue
        if "=" not in part:
            raise ValueError(f"FOREXBOT_MT5_SYMBOLS : « {part} » doit être de la forme XAUUSD=GOLD")
        ours, theirs = (x.strip() for x in part.split("=", 1))
        mapping[get_instrument(ours).symbol] = theirs
    return mapping


class Mt5DemoBroker:
    def __init__(self, symbol_map: Mapping[str, str] | None = None, suffix: str = "",
                 module: Any | None = None, deviation: int = DEFAULT_DEVIATION_POINTS) -> None:
        self.symbol_map = dict(symbol_map or {})
        self.suffix = suffix
        self._module = module
        self.deviation = deviation

    # --- connexion -----------------------------------------------------------------
    def _mt5(self) -> Any:
        if self._module is None:
            try:
                import MetaTrader5 as mt5
            except ImportError as exc:
                raise Mt5BrokerError("Paquet MetaTrader5 absent : pip install -e \".[mt5]\"") from exc
            self._module = mt5
        return self._module

    def _connect(self) -> Any:
        mt5 = self._mt5()
        if not mt5.initialize():
            raise Mt5BrokerError("Terminal MetaTrader 5 inaccessible (est-il ouvert et connecté ?) : "
                                 f"{mt5.last_error()}")
        info = mt5.account_info()
        if info is None:
            raise Mt5BrokerError("Aucun compte connecté dans le terminal MetaTrader 5")
        if info.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
            mt5.shutdown()
            raise RealAccountRefusedError(
                f"Le compte {info.login} n'est PAS un compte démo : le bot refuse de trader dessus."
            )
        return mt5

    def account(self) -> AccountView:
        mt5 = self._connect()
        info = mt5.account_info()
        return AccountView(int(info.login), str(info.server), str(info.currency), float(info.balance),
                           float(info.equity), info.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO)

    def broker_symbol(self, symbol: str) -> str:
        ours = get_instrument(symbol).symbol
        return self.symbol_map.get(ours, ours + self.suffix)

    @staticmethod
    def _symbol_info(mt5: Any, name: str) -> Any:
        if not mt5.symbol_select(name, True):
            raise Mt5BrokerError(f"Symbole {name} introuvable chez le courtier "
                                 "(règle FOREXBOT_MT5_SYMBOLS ou FOREXBOT_MT5_SUFFIX)")
        info = mt5.symbol_info(name)
        if info is None:
            raise Mt5BrokerError(f"Informations indisponibles pour {name}")
        return info

    @staticmethod
    def _tick(mt5: Any, name: str) -> Any:
        tick = mt5.symbol_info_tick(name)
        if tick is None or not (tick.bid > 0 and tick.ask > 0):
            raise Mt5BrokerError(f"Pas de cotation pour {name} (marché fermé ?)")
        return tick

    # --- calculs -------------------------------------------------------------------
    @staticmethod
    def round_volume(info: Any, lots: float) -> float:
        step = float(info.volume_step) or 0.01
        volume = round(round(lots / step) * step, 8)
        return min(max(volume, float(info.volume_min)), float(info.volume_max))

    @staticmethod
    def filling_type(mt5: Any, info: Any) -> int:
        if info.filling_mode & SYMBOL_FILLING_FOK:
            return mt5.ORDER_FILLING_FOK
        if info.filling_mode & SYMBOL_FILLING_IOC:
            return mt5.ORDER_FILLING_IOC
        return mt5.ORDER_FILLING_RETURN

    @staticmethod
    def _send(mt5: Any, request: dict[str, Any], what: str) -> Any:
        result = mt5.order_send(request)
        if result is None:
            raise Mt5BrokerError(f"{what} : aucune réponse du terminal ({mt5.last_error()})")
        if result.retcode not in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_PLACED):
            raise Mt5BrokerError(f"{what} refusé par le courtier (code {result.retcode} : {result.comment})")
        return result

    # --- ordres --------------------------------------------------------------------
    def open_market(self, symbol: str, side: Side, lots: float, stop: float, target: float) -> OrderResult:
        mt5 = self._connect()
        name = self.broker_symbol(symbol)
        info = self._symbol_info(mt5, name)
        tick = self._tick(mt5, name)
        price = tick.ask if side is Side.BUY else tick.bid
        volume = self.round_volume(info, lots)
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": name,
            "volume": volume,
            "type": mt5.ORDER_TYPE_BUY if side is Side.BUY else mt5.ORDER_TYPE_SELL,
            "price": price,
            "sl": round(stop, info.digits),
            "tp": round(target, info.digits),
            "deviation": self.deviation,
            "magic": MAGIC_NUMBER,
            "comment": ORDER_COMMENT,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self.filling_type(mt5, info),
        }
        result = self._send(mt5, request, f"Ouverture {side.label} {name}")
        logger.info("MT5 démo : %s %s %.2f lot, ticket %s", side.label, name, volume, result.order)
        return OrderResult(int(result.order), float(result.price or price), float(result.volume or volume))

    def open_tickets(self) -> set[int]:
        mt5 = self._connect()
        positions = mt5.positions_get() or ()
        return {int(p.ticket) for p in positions if p.magic == MAGIC_NUMBER}

    def closed_price(self, ticket: int) -> float | None:
        mt5 = self._connect()
        deals = mt5.history_deals_get(position=ticket) or ()
        exits = [d for d in deals if d.entry == mt5.DEAL_ENTRY_OUT]
        return float(exits[-1].price) if exits else None

    def close(self, ticket: int) -> float | None:
        """Ferme la position ; renvoie None si elle était déjà fermée."""
        mt5 = self._connect()
        positions = mt5.positions_get(ticket=ticket) or ()
        if not positions:
            return None
        position = positions[0]
        info = self._symbol_info(mt5, position.symbol)
        tick = self._tick(mt5, position.symbol)
        is_buy = position.type == mt5.ORDER_TYPE_BUY
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": position.symbol,
            "volume": position.volume,
            "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
            "position": ticket,
            "price": tick.bid if is_buy else tick.ask,
            "deviation": self.deviation,
            "magic": MAGIC_NUMBER,
            "comment": ORDER_COMMENT,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self.filling_type(mt5, info),
        }
        result = self._send(mt5, request, f"Fermeture du ticket {ticket}")
        return float(result.price or request["price"])

    def modify_stops(self, ticket: int, stop: float, target: float) -> None:
        mt5 = self._connect()
        positions = mt5.positions_get(ticket=ticket) or ()
        if not positions:
            raise Mt5BrokerError(f"Ticket {ticket} introuvable dans MT5")
        info = self._symbol_info(mt5, positions[0].symbol)
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": positions[0].symbol,
            "position": ticket,
            "sl": round(stop, info.digits),
            "tp": round(target, info.digits),
        }
        self._send(mt5, request, f"Modification du stop du ticket {ticket}")
