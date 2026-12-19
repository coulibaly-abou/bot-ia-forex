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
from forexbot.engine import CycleReport, record_entry_context, run_profile_cycle
from forexbot.instruments import get_instrument
from forexbot.metrics import portfolio_snapshot
from forexbot.models import Alert, AlertLevel, Position, Profile, RiskSettings, Side, TrendReport
from forexbot.mt5_broker import AccountView, Mt5BrokerError, TradingBroker
from forexbot.mt5_sync import apply_after_cycle, reconcile_before_cycle, send_opening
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
                 timeframe: str, candle_count: int, trading_broker: TradingBroker | None = None) -> None:
        self.repository = repository
        self.trading_broker = trading_broker
        self.provider = provider
        self.timeframe = timeframe
        self.candle_count = candle_count
        self._cycle_lock = threading.Lock()

    def _broker(self) -> TradingBroker:
        if self.trading_broker is None:
            raise Mt5BrokerError("Aucun courtier MT5 configuré pour ce service")
        return self.trading_broker

    def mt5_account(self) -> AccountView:
        return self._broker().account()

    def create_profile(self, profile_id: str, name: str, balance: float, watchlist: list[str],
                       risk: RiskSettings, mt5_demo: bool = False) -> Profile:
        validate_profile_id(profile_id)
        if self.repository.exists(profile_id):
            raise ValueError(f"Le profil {profile_id!r} existe déjà")
        if mt5_demo:
            self.mt5_account()  # vérifie dès la création que le terminal est sur un compte DÉMO
        symbols = tuple(dict.fromkeys(get_instrument(s).symbol for s in watchlist))
        profile = Profile(profile_id, name.strip(), balance, balance, symbols, risk, peak_equity=balance,
                          mt5_demo=mt5_demo)
        return self.repository.save(profile)

    def trend(self, symbol: str, timeframe: str | None = None) -> TrendReport:
        tf = timeframe or self.timeframe
        candles = self.provider.get_candles(symbol, tf, self.candle_count)
        return analyze_trend(get_instrument(symbol).symbol, candles, tf)

    def backtest(self, symbol: str, timeframe: str, count: int, risk: RiskSettings,
                 initial_balance: float, include_costs: bool = True) -> BacktestResult:
        candles = self.provider.get_candles(symbol, timeframe, count)
        return run_backtest(symbol, candles, timeframe, risk, initial_balance, include_costs)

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
            new_profile = record_entry_context(new_profile, position.id, trend)
            position = new_profile.position_by_id(position.id)
            if profile.mt5_demo:
                new_profile, alert = send_opening(new_profile, position, self._broker())
                if alert.level is AlertLevel.URGENT:
                    raise Mt5BrokerError(alert.message)
                position = new_profile.position_by_id(position.id)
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
                own_candles = {s: c for s, c in candles.items() if s in wanted}
                own_errors = {s: e for s, e in errors.items() if s in wanted}
                if profile.mt5_demo:
                    new_profile, report = self._run_mt5_profile(profile, own_candles, own_errors)
                else:
                    new_profile, report = run_profile_cycle(profile, own_candles, self.timeframe, own_errors)
                self.repository.save(new_profile)
                reports.append(report)
            return reports

    def _run_mt5_profile(self, profile: Profile, candles: dict, errors: dict) -> tuple[Profile, CycleReport]:
        """Cycle d'un profil branché sur le compte démo MT5. Si MT5 est injoignable, rien ne change."""
        try:
            broker = self._broker()
            broker.account()  # terminal ouvert et compte DÉMO, sinon on ne touche à rien
            synced, before = reconcile_before_cycle(profile, broker, utc_now_iso())
            new_profile, report = run_profile_cycle(synced, candles, self.timeframe, errors)
            new_profile, report = apply_after_cycle(new_profile, report, broker)
            return new_profile, replace(report, alerts=tuple(before) + report.alerts)
        except Mt5BrokerError as exc:
            _, report = run_profile_cycle(profile, candles, self.timeframe, errors)
            prices = {t.symbol: t.last_price for t in report.trends}
            frozen = replace(
                report, decisions=(), opened=(), closed=(), snapshot=portfolio_snapshot(profile, prices),
                alerts=(Alert(AlertLevel.URGENT, "*", f"MT5 indisponible, aucun ordre passé ce cycle : {exc}"),),
                errors=report.errors + (str(exc),),
            )
            return profile, frozen

    def reset_profile(self, profile_id: str) -> Profile:
        profile = self.repository.find_by_id(profile_id)
        if any(p.broker_ticket is not None for p in profile.positions):
            raise ValueError("Des positions sont ouvertes sur le compte démo MT5 : ferme-les d'abord")
        fresh = replace(profile, balance=profile.initial_balance, positions=(), history=(),
                        peak_equity=profile.initial_balance)
        return self.repository.save(fresh)
