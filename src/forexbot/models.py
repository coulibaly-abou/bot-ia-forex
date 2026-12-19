"""Objets métier immuables : profils, positions, réglages de risque, décisions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class PositionNotFoundError(KeyError):
    """Aucune position avec cet identifiant dans le profil."""


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    @property
    def label(self) -> str:
        return "achat" if self is Side.BUY else "vente"


class ExitAction(str, Enum):
    HOLD = "GARDER"
    TRAIL = "REMONTER_STOP"
    CLOSE = "COUPER"


class AlertLevel(str, Enum):
    INFO = "info"
    ATTENTION = "attention"
    URGENT = "urgent"


@dataclass(frozen=True)
class RiskSettings:
    """Règles de gestion du risque appliquées à un profil."""

    risk_per_trade_pct: float = 1.0
    max_open_positions: int = 3
    atr_stop_mult: float = 2.0
    reward_risk: float = 2.0
    trailing_atr_mult: float = 2.5
    min_trend_score: int = 40
    max_holding_bars: int = 120
    max_drawdown_pct: float = 10.0

    def __post_init__(self) -> None:
        checks = (
            (0 < self.risk_per_trade_pct <= 5, "risk_per_trade_pct doit être dans ]0 ; 5]"),
            (1 <= self.max_open_positions <= 20, "max_open_positions doit être entre 1 et 20"),
            (0.5 <= self.atr_stop_mult <= 10, "atr_stop_mult doit être entre 0,5 et 10"),
            (0.5 <= self.reward_risk <= 10, "reward_risk doit être entre 0,5 et 10"),
            (0.5 <= self.trailing_atr_mult <= 10, "trailing_atr_mult doit être entre 0,5 et 10"),
            (10 <= self.min_trend_score <= 90, "min_trend_score doit être entre 10 et 90"),
            (0 <= self.max_holding_bars <= 10_000, "max_holding_bars doit être entre 0 et 10000"),
            (1 <= self.max_drawdown_pct <= 90, "max_drawdown_pct doit être entre 1 et 90"),
        )
        errors = [message for ok, message in checks if not ok]
        if errors:
            raise ValueError("; ".join(errors))


@dataclass(frozen=True)
class Position:
    id: str
    symbol: str
    side: Side
    lots: float
    entry_price: float
    stop_loss: float
    take_profit: float
    initial_stop: float
    opened_at: str
    last_checked_at: str
    bars_held: int = 0
    broker_ticket: int | None = None
    entry_score: int | None = None
    entry_rsi: float | None = None
    entry_adx: float | None = None

    @property
    def initial_risk(self) -> float:
        """Distance de prix entre l'entrée et le stop initial (1 R)."""
        return abs(self.entry_price - self.initial_stop)


@dataclass(frozen=True)
class ClosedTrade:
    position: Position
    exit_price: float
    closed_at: str
    pnl_usd: float
    reason: str


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    initial_balance: float
    balance: float
    watchlist: tuple[str, ...]
    risk: RiskSettings = field(default_factory=RiskSettings)
    positions: tuple[Position, ...] = ()
    history: tuple[ClosedTrade, ...] = ()
    peak_equity: float = 0.0
    mt5_demo: bool = False

    def position_by_id(self, position_id: str) -> Position:
        for position in self.positions:
            if position.id == position_id:
                return position
        raise PositionNotFoundError(f"Position {position_id!r} introuvable dans le profil {self.id!r}")

    def has_position_on(self, symbol: str) -> bool:
        return any(p.symbol == symbol for p in self.positions)


@dataclass(frozen=True)
class TrendReport:
    symbol: str
    timeframe: str
    as_of: str
    last_price: float
    direction: str
    score: int
    rsi: float
    atr: float
    adx: float
    ema_fast: float
    ema_slow: float
    ema_long: float
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class ExitDecision:
    position_id: str
    symbol: str
    action: ExitAction
    reason: str
    exit_price: float | None = None
    new_stop: float | None = None


@dataclass(frozen=True)
class EntrySignal:
    symbol: str
    side: Side
    entry_price: float
    stop_loss: float
    take_profit: float
    score: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Alert:
    level: AlertLevel
    symbol: str
    message: str
