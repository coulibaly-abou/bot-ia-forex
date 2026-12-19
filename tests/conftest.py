from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from forexbot.models import Position, Profile, RiskSettings, Side, TrendReport
from forexbot.providers import SyntheticProvider

T0 = "2026-01-01T00:00:00+00:00"


def candles_from_closes(closes: list[float], spread: float = 0.0005, start: str = "2026-01-01") -> pd.DataFrame:
    close = np.asarray(closes, dtype=float)
    open_ = np.concatenate([[close[0]], close[:-1]])
    index = pd.date_range(start=start, periods=len(close), freq="1h", tz="UTC")
    return pd.DataFrame({
        "open": open_,
        "high": np.maximum(open_, close) + spread,
        "low": np.minimum(open_, close) - spread,
        "close": close,
    }, index=index)


def make_trend(**overrides: object) -> TrendReport:
    base = TrendReport(
        symbol="EURUSD", timeframe="H1", as_of="2026-01-10T00:00:00+00:00", last_price=1.1000,
        direction="HAUSSIER", score=60, rsi=55.0, atr=0.0010, adx=30.0,
        ema_fast=1.0995, ema_slow=1.0980, ema_long=1.0950, reasons=("test",),
    )
    return replace(base, **overrides)


def make_position(**overrides: object) -> Position:
    base = Position(
        id="EURUSD-1", symbol="EURUSD", side=Side.BUY, lots=0.10, entry_price=1.1000,
        stop_loss=1.0980, take_profit=1.1040, initial_stop=1.0980, opened_at=T0, last_checked_at=T0,
    )
    return replace(base, **overrides)


def make_profile(**overrides: object) -> Profile:
    base = Profile(id="test", name="Test", initial_balance=10_000.0, balance=10_000.0,
                   watchlist=("EURUSD",), risk=RiskSettings(), peak_equity=10_000.0)
    return replace(base, **overrides)


@pytest.fixture
def synthetic() -> SyntheticProvider:
    return SyntheticProvider(seed=7)


@pytest.fixture
def uptrend() -> pd.DataFrame:
    rng = np.random.default_rng(1)
    closes = 1.10 * np.exp(np.cumsum(0.0008 + rng.normal(0, 0.0003, 300)))
    return candles_from_closes(list(closes))


@pytest.fixture
def downtrend() -> pd.DataFrame:
    rng = np.random.default_rng(2)
    closes = 1.10 * np.exp(np.cumsum(-0.0008 + rng.normal(0, 0.0003, 300)))
    return candles_from_closes(list(closes))
