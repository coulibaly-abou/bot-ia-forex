"""Sorties, courtier fictif, mesures, cycle multi-profils et backtest."""

from __future__ import annotations

from dataclasses import replace

import pandas as pd
import pytest
from conftest import T0, make_position, make_profile, make_trend

from forexbot.backtest import run_backtest
from forexbot.broker import BrokerError, close_position, open_position, update_position
from forexbot.engine import candles_after, manage_position, run_profile_cycle, to_utc, try_entry
from forexbot.exits import evaluate_exit, profit_in_r
from forexbot.metrics import max_drawdown_pct, portfolio_snapshot, trade_stats
from forexbot.models import AlertLevel, EntrySignal, ExitAction, RiskSettings, Side
from forexbot.providers import SyntheticProvider
from forexbot.trend import InsufficientDataError

RISK = RiskSettings()


def bar(open_: float, high: float, low: float, close: float, when: str = "2026-01-01T01:00:00+00:00") -> pd.DataFrame:
    return pd.DataFrame({"open": [open_], "high": [high], "low": [low], "close": [close]},
                        index=pd.DatetimeIndex([pd.Timestamp(when)]))


class TestExits:
    def test_stop_loss_hit_closes_at_stop(self) -> None:
        decision = evaluate_exit(make_position(), bar(1.0995, 1.1000, 1.0975, 1.0990), make_trend(), RISK)
        assert decision.action is ExitAction.CLOSE
        assert decision.exit_price == pytest.approx(1.0980)
        assert "stop-loss" in decision.reason

    def test_gap_below_stop_fills_at_open(self) -> None:
        decision = evaluate_exit(make_position(), bar(1.0970, 1.0975, 1.0960, 1.0965), make_trend(), RISK)
        assert decision.exit_price == pytest.approx(1.0970)

    def test_take_profit_hit(self) -> None:
        decision = evaluate_exit(make_position(), bar(1.1030, 1.1045, 1.1025, 1.1035), make_trend(), RISK)
        assert decision.action is ExitAction.CLOSE
        assert decision.exit_price == pytest.approx(1.1040)
        assert "objectif" in decision.reason

    def test_stop_wins_when_both_hit_in_same_bar(self) -> None:
        decision = evaluate_exit(make_position(), bar(1.1000, 1.1050, 1.0970, 1.1000), make_trend(), RISK)
        assert decision.exit_price == pytest.approx(1.0980)

    def test_sell_stop_hit(self) -> None:
        position = make_position(side=Side.SELL, stop_loss=1.1020, initial_stop=1.1020, take_profit=1.0960)
        decision = evaluate_exit(position, bar(1.1005, 1.1025, 1.1000, 1.1010), make_trend(score=-60), RISK)
        assert decision.action is ExitAction.CLOSE
        assert decision.exit_price == pytest.approx(1.1020)

    def test_sell_take_profit_hit(self) -> None:
        position = make_position(side=Side.SELL, stop_loss=1.1020, initial_stop=1.1020, take_profit=1.0960)
        decision = evaluate_exit(position, bar(1.0970, 1.0975, 1.0950, 1.0960), make_trend(score=-60), RISK)
        assert decision.exit_price == pytest.approx(1.0960)

    def test_current_price_below_stop_closes_even_without_new_bar(self) -> None:
        decision = evaluate_exit(make_position(), bar(1, 1, 1, 1).iloc[0:0], make_trend(last_price=1.0975), RISK)
        assert decision.action is ExitAction.CLOSE
        assert "franchi" in decision.reason

    def test_current_price_above_target_closes(self) -> None:
        decision = evaluate_exit(make_position(), bar(1, 1, 1, 1).iloc[0:0], make_trend(last_price=1.1045), RISK)
        assert decision.action is ExitAction.CLOSE
        assert "dépassé" in decision.reason

    def test_trend_reversal_cuts_position(self) -> None:
        decision = evaluate_exit(make_position(), bar(1.1, 1.1005, 1.0995, 1.1),
                                 make_trend(score=-55, direction="BAISSIER"), RISK)
        assert decision.action is ExitAction.CLOSE
        assert "retournement" in decision.reason

    def test_exhaustion_takes_profit(self) -> None:
        position = make_position(take_profit=1.1100)
        decision = evaluate_exit(position, bar(1.103, 1.1035, 1.1025, 1.1032),
                                 make_trend(last_price=1.1032, rsi=80.0), RISK)
        assert decision.action is ExitAction.CLOSE
        assert "encaisse" in decision.reason

    def test_stagnating_position_is_cut(self) -> None:
        position = make_position(bars_held=200)
        decision = evaluate_exit(position, bar(1.1, 1.1005, 1.0995, 1.1001), make_trend(last_price=1.1001), RISK)
        assert decision.action is ExitAction.CLOSE
        assert "stagne" in decision.reason

    def test_trailing_stop_moves_up_after_one_r(self) -> None:
        position = make_position(take_profit=1.1100)
        decision = evaluate_exit(position, bar(1.1025, 1.1031, 1.1024, 1.1030),
                                 make_trend(last_price=1.1030, atr=0.0004), RISK)
        assert decision.action is ExitAction.TRAIL
        assert decision.new_stop == pytest.approx(1.1020)

    def test_trailing_stop_at_least_breakeven(self) -> None:
        position = make_position(take_profit=1.1100)
        decision = evaluate_exit(position, bar(1.1025, 1.1026, 1.1019, 1.1021),
                                 make_trend(last_price=1.1021, atr=0.0020), RISK)
        assert decision.action is ExitAction.TRAIL
        assert decision.new_stop == pytest.approx(1.1000)

    def test_trailing_never_moves_stop_backwards(self) -> None:
        position = make_position(stop_loss=1.1025, take_profit=1.1100)
        decision = evaluate_exit(position, bar(1.103, 1.1031, 1.1029, 1.1030),
                                 make_trend(last_price=1.1030, atr=0.0010), RISK)
        assert decision.action is ExitAction.HOLD

    def test_trailing_stop_hit_is_labelled(self) -> None:
        position = make_position(stop_loss=1.1010)
        decision = evaluate_exit(position, bar(1.1015, 1.1016, 1.1005, 1.1012), make_trend(), RISK)
        assert "stop suiveur" in decision.reason

    def test_hold_when_nothing_happens(self) -> None:
        decision = evaluate_exit(make_position(), bar(1.1, 1.1005, 1.0995, 1.1002), make_trend(last_price=1.1002), RISK)
        assert decision.action is ExitAction.HOLD

    def test_profit_in_r(self) -> None:
        assert profit_in_r(make_position(), 1.1040) == pytest.approx(2.0)
        assert profit_in_r(make_position(initial_stop=1.1000), 1.2) == 0.0


class TestBroker:
    def test_open_then_close_updates_balance(self) -> None:
        profile, position = open_position(make_profile(), "eurusd", Side.BUY, 0.5, 1.1000, 1.0980, 1.1040, T0)
        assert position.symbol == "EURUSD"
        assert len(profile.positions) == 1
        closed_profile, trade = close_position(profile, position.id, 1.1040, "objectif", T0)
        assert trade.pnl_usd == pytest.approx(200.0)
        assert closed_profile.balance == pytest.approx(10_200.0)
        assert closed_profile.positions == ()
        assert profile.balance == 10_000.0  # l'original n'est pas modifié

    @pytest.mark.parametrize(("side", "stop", "target"), [
        (Side.BUY, 1.1010, 1.1040), (Side.BUY, 1.0980, 1.0990),
        (Side.SELL, 1.0990, 1.0960), (Side.SELL, 1.1020, 1.1030),
    ])
    def test_rejects_levels_on_wrong_side(self, side: Side, stop: float, target: float) -> None:
        with pytest.raises(BrokerError):
            open_position(make_profile(), "EURUSD", side, 0.1, 1.1000, stop, target, T0)

    def test_rejects_non_positive_prices(self) -> None:
        with pytest.raises(BrokerError, match="positifs"):
            open_position(make_profile(), "EURUSD", Side.BUY, 0.1, 0.0, 1.0, 1.2, T0)

    def test_rejects_bad_lots(self) -> None:
        with pytest.raises(BrokerError, match="Taille"):
            open_position(make_profile(), "EURUSD", Side.BUY, 0.0, 1.1, 1.09, 1.12, T0)

    def test_rejects_duplicate_symbol(self) -> None:
        profile, _ = open_position(make_profile(), "EURUSD", Side.BUY, 0.1, 1.1, 1.09, 1.12, T0)
        with pytest.raises(BrokerError, match="déjà"):
            open_position(profile, "EURUSD", Side.SELL, 0.1, 1.1, 1.11, 1.08, T0)

    def test_rejects_when_max_positions_reached(self) -> None:
        profile = make_profile(risk=RiskSettings(max_open_positions=1))
        profile, _ = open_position(profile, "EURUSD", Side.BUY, 0.1, 1.1, 1.09, 1.12, T0)
        with pytest.raises(BrokerError, match="maximal"):
            open_position(profile, "GBPUSD", Side.BUY, 0.1, 1.3, 1.29, 1.32, T0)

    def test_close_rejects_bad_price_and_unknown_id(self) -> None:
        profile, position = open_position(make_profile(), "EURUSD", Side.BUY, 0.1, 1.1, 1.09, 1.12, T0)
        with pytest.raises(BrokerError):
            close_position(profile, position.id, 0.0, "x", T0)
        with pytest.raises(KeyError):
            close_position(profile, "inconnu", 1.1, "x", T0)

    def test_update_position_returns_copy(self) -> None:
        profile = make_profile(positions=(make_position(),))
        updated = update_position(profile, "EURUSD-1", stop_loss=1.0990)
        assert updated.positions[0].stop_loss == 1.0990
        assert profile.positions[0].stop_loss == 1.0980


class TestMetrics:
    def test_trade_stats_empty(self) -> None:
        stats = trade_stats([])
        assert stats.trades == 0
        assert stats.profit_factor is None

    def test_trade_stats_values(self) -> None:
        profile = make_profile()
        for exit_price in (1.1040, 1.0980, 1.1020):
            profile, position = open_position(profile, "EURUSD", Side.BUY, 0.5, 1.1, 1.098, 1.105, T0)
            profile, _ = close_position(profile, position.id, exit_price, "x", T0)
        stats = trade_stats(profile.history)
        assert stats.trades == 3
        assert stats.wins == 2
        assert stats.profit_factor == pytest.approx(3.0)
        assert stats.total_pnl_usd == pytest.approx(200.0)

    def test_max_drawdown(self) -> None:
        assert max_drawdown_pct([100, 120, 90, 130, 117]) == pytest.approx(25.0)
        assert max_drawdown_pct([]) == 0.0

    def test_snapshot_includes_unrealized(self) -> None:
        profile = make_profile(positions=(make_position(lots=1.0),))
        snapshot = portfolio_snapshot(profile, {"EURUSD": 1.1010})
        assert snapshot.unrealized_usd == pytest.approx(100.0)
        assert snapshot.equity == pytest.approx(10_100.0)
        assert snapshot.return_pct == pytest.approx(1.0)

    def test_snapshot_without_price(self) -> None:
        snapshot = portfolio_snapshot(make_profile(positions=(make_position(),)), {})
        assert snapshot.open_positions[0].unrealized_usd is None
        assert snapshot.equity == 10_000.0


class TestEngine:
    def test_to_utc_and_candles_after(self, uptrend: pd.DataFrame) -> None:
        assert str(to_utc("2026-01-01 00:00").tz) == "UTC"
        after = candles_after(uptrend, uptrend.index[-3].isoformat())
        assert len(after) == 2
        naive = uptrend.tz_localize(None)
        assert len(candles_after(naive, uptrend.index[-3].isoformat())) == 2

    def test_manage_position_updates_checkpoint(self) -> None:
        profile = make_profile(positions=(make_position(),))
        candles = bar(1.1, 1.1005, 1.0995, 1.1002, "2026-01-02T00:00:00+00:00")
        trend = make_trend(last_price=1.1002, as_of="2026-01-02T00:00:00+00:00")
        new_profile, decision, trade = manage_position(profile, profile.positions[0], candles, trend,
                                                       last_bar_complete=True)
        assert decision.action is ExitAction.HOLD and trade is None
        assert new_profile.positions[0].bars_held == 1
        assert to_utc(new_profile.positions[0].last_checked_at) == to_utc("2026-01-02T00:00:00+00:00")

    def test_try_entry_opens_position(self) -> None:
        profile, position, signal = try_entry(make_profile(), make_trend())
        assert position is not None and signal is not None
        assert len(profile.positions) == 1

    def test_try_entry_skips_when_too_small_budget(self) -> None:
        profile, position, signal = try_entry(make_profile(balance=10.0), make_trend())
        assert position is None and signal is not None

    def test_try_entry_skips_existing_symbol(self) -> None:
        profile = make_profile(positions=(make_position(),))
        assert try_entry(profile, make_trend())[1] is None

    def test_cycle_closes_position_on_reversal(self, downtrend: pd.DataFrame) -> None:
        entry = float(downtrend["close"].iloc[-30])
        position = make_position(entry_price=entry, stop_loss=entry * 0.9, initial_stop=entry * 0.9,
                                 take_profit=entry * 1.2, last_checked_at=downtrend.index[-30].isoformat())
        profile = make_profile(positions=(position,))
        new_profile, report = run_profile_cycle(profile, {"EURUSD": downtrend}, "H1")
        assert new_profile.positions == () or report.opened  # position coupée, éventuellement une vente ouverte
        assert len(report.closed) == 1
        assert report.alerts[0].level is AlertLevel.URGENT
        assert "COUPER" in report.alerts[0].message

    def test_cycle_reports_missing_data(self) -> None:
        profile = make_profile(positions=(make_position(),))
        new_profile, report = run_profile_cycle(profile, {}, "H1", {"EURUSD": "réseau coupé"})
        assert new_profile.positions == profile.positions
        assert any("non surveillée" in a.message for a in report.alerts)
        assert "EURUSD : réseau coupé" in report.errors

    def test_cycle_records_insufficient_data(self, uptrend: pd.DataFrame) -> None:
        _, report = run_profile_cycle(make_profile(), {"EURUSD": uptrend.head(10)}, "H1")
        assert report.errors

    def test_cycle_suspends_entries_after_drawdown(self, uptrend: pd.DataFrame) -> None:
        profile = make_profile(balance=8_000.0, peak_equity=10_000.0)
        new_profile, report = run_profile_cycle(profile, {"EURUSD": uptrend}, "H1")
        assert new_profile.positions == ()
        assert any("suspendues" in a.message for a in report.alerts)

    def test_cycle_does_not_mutate_input(self, uptrend: pd.DataFrame) -> None:
        profile = make_profile()
        run_profile_cycle(profile, {"EURUSD": uptrend}, "H1")
        assert profile.positions == ()


class TestBacktest:
    def test_backtest_runs_on_synthetic_market(self) -> None:
        candles = SyntheticProvider(seed=3).get_candles("EURUSD", "H1", 800)
        result = run_backtest("EURUSD", candles, "H1")
        assert result.bars_tested == 600
        assert result.stats.trades > 0
        assert len(result.equity_curve) == 600
        assert result.final_balance == pytest.approx(10_000 + result.stats.total_pnl_usd, abs=0.05)
        assert 0 <= result.max_drawdown_pct < 100

    def test_backtest_needs_enough_candles(self, uptrend: pd.DataFrame) -> None:
        with pytest.raises(InsufficientDataError):
            run_backtest("EURUSD", uptrend.head(100), "H1")

    def test_backtest_rejects_bad_balance(self, uptrend: pd.DataFrame) -> None:
        with pytest.raises(ValueError):
            run_backtest("EURUSD", uptrend, "H1", initial_balance=0)

    def test_backtest_closes_open_positions_at_end(self, uptrend: pd.DataFrame,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
        def always_buy(trend, risk):
            return EntrySignal(trend.symbol, Side.BUY, trend.last_price, trend.last_price * 0.99,
                               trend.last_price * 1.5, trend.score, ("test",))

        monkeypatch.setattr("forexbot.engine.find_entry", always_buy)
        risk = replace(RISK, max_holding_bars=0, min_trend_score=90)
        result = run_backtest("EURUSD", uptrend, "H1", risk)
        assert result.trades[-1].reason == "clôture en fin de backtest"
        assert result.final_balance == pytest.approx(10_000 + result.stats.total_pnl_usd, abs=0.05)


class TestReviewFixes:
    def test_forming_bar_wick_is_scanned_next_cycle(self) -> None:
        """Cycle 1 : la bougie de 01:00 est en formation. Cycle 2 : elle est clôturée avec une mèche sous le stop."""
        profile = make_profile(positions=(make_position(),))
        forming = pd.concat([bar(1.1, 1.1005, 1.0995, 1.1002, "2026-01-01T00:30:00+00:00"),
                             bar(1.1002, 1.1006, 1.0998, 1.1003, "2026-01-01T01:00:00+00:00")])
        trend1 = make_trend(last_price=1.1003, as_of="2026-01-01T01:00:00+00:00")
        profile, decision, _ = manage_position(profile, profile.positions[0], forming, trend1)
        assert decision.action is ExitAction.HOLD
        assert to_utc(profile.positions[0].last_checked_at) == to_utc("2026-01-01T00:30:00+00:00")

        completed = pd.concat([forming.iloc[:1], bar(1.1002, 1.1006, 1.0975, 1.1001, "2026-01-01T01:00:00+00:00"),
                               bar(1.1001, 1.1004, 1.0999, 1.1002, "2026-01-01T02:00:00+00:00")])
        trend2 = make_trend(last_price=1.1002, as_of="2026-01-01T02:00:00+00:00")
        _, decision, trade = manage_position(profile, profile.positions[0], completed, trend2)
        assert decision.action is ExitAction.CLOSE and trade is not None
        assert decision.exit_price == pytest.approx(1.0980)

    def test_entry_error_does_not_abort_cycle(self, uptrend: pd.DataFrame, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(trend, risk):
            raise ValueError("ATR invalide")

        monkeypatch.setattr("forexbot.engine.find_entry", broken)
        new_profile, report = run_profile_cycle(make_profile(), {"EURUSD": uptrend}, "H1")
        assert new_profile.positions == ()
        assert any("entrée impossible" in e for e in report.errors)

    def test_backtest_respects_drawdown_breaker(self, uptrend: pd.DataFrame, monkeypatch: pytest.MonkeyPatch) -> None:
        def always_sell(trend, risk):  # vendre dans une hausse : pertes garanties
            return EntrySignal(trend.symbol, Side.SELL, trend.last_price, trend.last_price * 1.002,
                               trend.last_price * 0.9, trend.score, ("test",))

        monkeypatch.setattr("forexbot.engine.find_entry", always_sell)
        risk = replace(RISK, risk_per_trade_pct=5, max_drawdown_pct=10, min_trend_score=90)
        result = run_backtest("EURUSD", uptrend, "H1", risk)
        assert result.max_drawdown_pct < 20  # sans coupe-circuit, une vente à chaque bougie ruinerait le compte
        assert result.stats.trades < 10
