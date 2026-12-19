"""Couche service : relie stockage, données de marché et moteur (utilisée par l'API et la CLI)."""

from __future__ import annotations

import math
import threading
from dataclasses import fields, is_dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from forexbot.backtest import BacktestResult, run_backtest
from forexbot.broker import open_position
from forexbot.engine import CycleReport, run_profile_cycle
from forexbot.instruments import get_instrument
from forexbot.models import Position, Profile, RiskSettings, Side, TrendReport
from forexbot.providers import MarketDataProvider, fetch_all
from forexbot.risk import initial_stops
from forexbot.store import JsonProfileRepository, validate_profile_id
from forexbot.trend import analyze_trend


def to_jsonable(value: Any) -> Any:
    """Convertit dataclasses, enums et tuples en types JSON (NaN et infini deviennent null)."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


class BotService:
    def __init__(self, repository: JsonProfileRepository, provider: MarketDataProvider,
                 timeframe: str, candle_count: int) -> None:
        self.repository = repository
        self.provider = provider
        self.timeframe = timeframe
        self.candle_count = candle_count
        self._cycle_lock = threading.Lock()

    def create_profile(self, profile_id: str, name: str, balance: float, watchlist: list[str],
                       risk: RiskSettings) -> Profile:
        validate_profile_id(profile_id)
        if self.repository.exists(profile_id):
            raise ValueError(f"Le profil {profile_id!r} existe déjà")
        symbols = tuple(dict.fromkeys(get_instrument(s).symbol for s in watchlist))
        profile = Profile(profile_id, name.strip(), balance, balance, symbols, risk, peak_equity=balance)
        return self.repository.save(profile)

    def trend(self, symbol: str, timeframe: str | None = None) -> TrendReport:
        tf = timeframe or self.timeframe
        candles = self.provider.get_candles(symbol, tf, self.candle_count)
        return analyze_trend(get_instrument(symbol).symbol, candles, tf)

    def backtest(self, symbol: str, timeframe: str, count: int, risk: RiskSettings,
                 initial_balance: float) -> BacktestResult:
        candles = self.provider.get_candles(symbol, timeframe, count)
        return run_backtest(symbol, candles, timeframe, risk, initial_balance)

    def open_manual_position(self, profile_id: str, symbol: str, side: Side, lots: float,
                             stop: float | None, target: float | None) -> Position:
        """Enregistre une position prise par l'utilisateur, au prix actuel du marché.

        Sans stop ni objectif fournis, ils sont placés automatiquement à partir de l'ATR.
        """
        with self._cycle_lock:
            profile = self.repository.find_by_id(profile_id)
            trend = self.trend(symbol)
            auto_stop, auto_target = initial_stops(side, trend.last_price, trend.atr, profile.risk)
            new_profile, position = open_position(
                profile, trend.symbol, side, lots, trend.last_price,
                stop if stop is not None else auto_stop,
                target if target is not None else auto_target,
                trend.as_of,
            )
            self.repository.save(new_profile)
            return position

    def run_cycle(self, profile_ids: list[str] | None = None) -> list[CycleReport]:
        """Analyse tous les profils (ou ceux demandés) avec un seul téléchargement par symbole."""
        with self._cycle_lock:
            profiles = ([self.repository.find_by_id(pid) for pid in profile_ids]
                        if profile_ids else self.repository.find_all())
            symbols = sorted({s for p in profiles for s in (*p.watchlist, *(x.symbol for x in p.positions))})
            candles, errors = fetch_all(self.provider, symbols, self.timeframe, self.candle_count)
            reports = []
            for profile in profiles:
                wanted = set(profile.watchlist) | {p.symbol for p in profile.positions}
                new_profile, report = run_profile_cycle(
                    profile,
                    {s: c for s, c in candles.items() if s in wanted},
                    self.timeframe,
                    {s: e for s, e in errors.items() if s in wanted},
                )
                self.repository.save(new_profile)
                reports.append(report)
            return reports

    def reset_profile(self, profile_id: str) -> Profile:
        profile = self.repository.find_by_id(profile_id)
        fresh = replace(profile, balance=profile.initial_balance, positions=(), history=(),
                        peak_equity=profile.initial_balance)
        return self.repository.save(fresh)
