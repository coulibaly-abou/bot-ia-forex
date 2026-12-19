"""Instruments, indicateurs, tendance, taille de position et signaux d'entrée."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from conftest import candles_from_closes, make_trend

from forexbot.entries import find_entry
from forexbot.indicators import adx, atr, compute_indicators, ema, rsi, validate_candles
from forexbot.instruments import UnknownInstrumentError, get_instrument, pnl_usd, price_to_pips
from forexbot.models import RiskSettings, Side
from forexbot.risk import initial_stops, position_size
from forexbot.trend import DOWN, NEUTRAL, UP, InsufficientDataError, analyze_trend, direction_of


class TestInstruments:
    def test_get_instrument_normalises_symbol(self) -> None:
        assert get_instrument(" eurusd ").symbol == "EURUSD"

    def test_unknown_instrument_raises(self) -> None:
        with pytest.raises(UnknownInstrumentError, match="EURGBP"):
            get_instrument("EURGBP")

    def test_pnl_usd_quoted_pair_buy_gain(self) -> None:
        # 1 lot EURUSD, +100 pips = +1000 $
        assert pnl_usd(get_instrument("EURUSD"), Side.BUY, 1.1000, 1.1100, 1.0) == pytest.approx(1000.0)

    def test_pnl_usd_sell_loses_when_price_rises(self) -> None:
        assert pnl_usd(get_instrument("EURUSD"), Side.SELL, 1.1000, 1.1010, 0.5) == pytest.approx(-50.0)

    def test_pnl_usd_usd_base_pair_converts_with_exit_price(self) -> None:
        # 1 lot USDJPY, +1 yen = 100 000 JPY / 151 = 662,25 $
        assert pnl_usd(get_instrument("USDJPY"), Side.BUY, 150.0, 151.0, 1.0) == pytest.approx(100_000 / 151)

    def test_pnl_usd_rejects_non_positive_exit_for_usd_base(self) -> None:
        with pytest.raises(ValueError):
            pnl_usd(get_instrument("USDJPY"), Side.BUY, 150.0, 0.0, 1.0)

    def test_gold_contract_is_100_ounces(self) -> None:
        assert pnl_usd(get_instrument("XAUUSD"), Side.BUY, 2300.0, 2310.0, 1.0) == pytest.approx(1000.0)

    def test_price_to_pips(self) -> None:
        assert price_to_pips(get_instrument("EURUSD"), 0.0025) == pytest.approx(25.0)


class TestIndicators:
    def test_ema_of_constant_is_constant(self) -> None:
        series = pd.Series([2.0] * 30)
        assert ema(series, 10).iloc[-1] == pytest.approx(2.0)

    def test_rsi_is_100_when_price_only_rises(self) -> None:
        assert rsi(pd.Series(np.arange(1.0, 40.0))).iloc[-1] == pytest.approx(100.0)

    def test_rsi_is_50_when_price_is_flat(self) -> None:
        assert rsi(pd.Series([1.0] * 40)).iloc[-1] == pytest.approx(50.0)

    def test_rsi_low_when_price_falls(self) -> None:
        assert rsi(pd.Series(np.arange(40.0, 1.0, -1.0))).iloc[-1] < 5

    def test_atr_equals_constant_range(self) -> None:
        candles = candles_from_closes([1.0] * 50, spread=0.01)
        assert atr(candles).iloc[-1] == pytest.approx(0.02)

    def test_adx_high_in_strong_trend(self, uptrend: pd.DataFrame) -> None:
        assert adx(uptrend).iloc[-1] > 25

    def test_compute_indicators_has_all_columns(self, uptrend: pd.DataFrame) -> None:
        result = compute_indicators(uptrend)
        assert {"ema_fast", "ema_slow", "ema_long", "rsi", "atr", "macd_hist", "adx", "slope_atr"} <= set(result)
        assert not result.iloc[-1].isna().any()

    def test_validate_rejects_missing_columns(self) -> None:
        with pytest.raises(ValueError, match="manquantes"):
            validate_candles(pd.DataFrame({"close": [1.0]}))

    def test_validate_rejects_nan(self) -> None:
        candles = candles_from_closes([1.0, 1.1, 1.2])
        candles.iloc[1, 0] = np.nan
        with pytest.raises(ValueError, match="manquantes"):
            validate_candles(candles)

    def test_validate_rejects_unsorted(self) -> None:
        candles = candles_from_closes([1.0, 1.1, 1.2]).iloc[::-1]
        with pytest.raises(ValueError, match="triées"):
            validate_candles(candles)


class TestTrend:
    def test_uptrend_is_bullish(self, uptrend: pd.DataFrame) -> None:
        report = analyze_trend("EURUSD", uptrend, "H1")
        assert report.direction == UP
        assert report.score >= 60
        assert report.last_price == pytest.approx(uptrend["close"].iloc[-1])

    def test_downtrend_is_bearish(self, downtrend: pd.DataFrame) -> None:
        report = analyze_trend("EURUSD", downtrend, "H1")
        assert report.direction == DOWN
        assert report.score <= -40

    def test_flat_market_is_neutral(self) -> None:
        rng = np.random.default_rng(3)
        closes = 1.10 + rng.normal(0, 0.0002, 300)
        report = analyze_trend("EURUSD", candles_from_closes(list(closes)), "H1")
        assert abs(report.score) < 60
        assert any("ADX" in r for r in report.reasons) or report.direction == NEUTRAL

    def test_score_bounded(self, uptrend: pd.DataFrame) -> None:
        assert -100 <= analyze_trend("EURUSD", uptrend, "H1").score <= 100

    def test_too_few_candles_raises(self, uptrend: pd.DataFrame) -> None:
        with pytest.raises(InsufficientDataError):
            analyze_trend("EURUSD", uptrend.head(20), "H1")

    @pytest.mark.parametrize(("score", "expected"), [(25, UP), (24, NEUTRAL), (-24, NEUTRAL), (-25, DOWN)])
    def test_direction_thresholds(self, score: int, expected: str) -> None:
        assert direction_of(score) == expected


class TestRisk:
    def test_initial_stops_buy(self) -> None:
        stop, target = initial_stops(Side.BUY, 1.1000, 0.0010, RiskSettings(atr_stop_mult=2, reward_risk=2))
        assert stop == pytest.approx(1.0980)
        assert target == pytest.approx(1.1040)

    def test_initial_stops_sell(self) -> None:
        stop, target = initial_stops(Side.SELL, 1.1000, 0.0010, RiskSettings(atr_stop_mult=2, reward_risk=2))
        assert stop == pytest.approx(1.1020)
        assert target == pytest.approx(1.0960)

    @pytest.mark.parametrize("bad_atr", [0.0, -1.0, float("nan")])
    def test_initial_stops_rejects_bad_atr(self, bad_atr: float) -> None:
        with pytest.raises(ValueError):
            initial_stops(Side.BUY, 1.1, bad_atr, RiskSettings())

    def test_initial_stops_rejects_negative_stop(self) -> None:
        with pytest.raises(ValueError, match="négatif"):
            initial_stops(Side.BUY, 1.0, 1.0, RiskSettings())

    def test_position_size_respects_risk_budget(self) -> None:
        # 1 % de 10 000 $ = 100 $ ; stop à 20 pips = 200 $/lot -> 0,5 lot
        lots = position_size(get_instrument("EURUSD"), Side.BUY, 10_000, 1.0, 1.1000, 1.0980)
        assert lots == pytest.approx(0.5)

    def test_position_size_rounds_down(self) -> None:
        lots = position_size(get_instrument("EURUSD"), Side.BUY, 10_000, 1.0, 1.1000, 1.0970)
        assert lots == pytest.approx(0.33)

    def test_position_size_zero_when_budget_too_small(self) -> None:
        assert position_size(get_instrument("EURUSD"), Side.BUY, 50, 1.0, 1.1000, 1.0900) == 0.0

    def test_position_size_zero_balance(self) -> None:
        assert position_size(get_instrument("EURUSD"), Side.BUY, 0, 1.0, 1.1, 1.09) == 0.0

    def test_position_size_rejects_stop_equal_entry(self) -> None:
        with pytest.raises(ValueError):
            position_size(get_instrument("EURUSD"), Side.BUY, 1000, 1.0, 1.1, 1.1)

    def test_risk_settings_validation(self) -> None:
        with pytest.raises(ValueError, match="risk_per_trade_pct"):
            RiskSettings(risk_per_trade_pct=12)


class TestEntries:
    def test_buy_signal_on_healthy_uptrend(self) -> None:
        signal = find_entry(make_trend(), RiskSettings())
        assert signal is not None
        assert signal.side is Side.BUY
        assert signal.stop_loss < signal.entry_price < signal.take_profit

    def test_sell_signal_on_healthy_downtrend(self) -> None:
        trend = make_trend(score=-60, direction="BAISSIER", ema_fast=1.1005, ema_slow=1.1020, rsi=45.0)
        signal = find_entry(trend, RiskSettings())
        assert signal is not None
        assert signal.side is Side.SELL
        assert signal.take_profit < signal.entry_price < signal.stop_loss

    @pytest.mark.parametrize("overrides", [
        {"score": 20},                    # tendance trop faible
        {"adx": 15.0},                    # pas de tendance
        {"rsi": 80.0},                    # surachat
        {"ema_fast": 1.0950},             # prix trop loin de l'EMA20 : on ne court pas après
        {"ema_slow": 1.1050},             # prix sous l'EMA50 alors que score haussier
        {"atr": 0.0},
    ])
    def test_no_signal_when_conditions_missing(self, overrides: dict[str, object]) -> None:
        assert find_entry(make_trend(**overrides), RiskSettings()) is None
