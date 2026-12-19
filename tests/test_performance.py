"""Mesure de la performance : espérance en R, rapport par paire et par sortie, journal, frais du backtest."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from conftest import T0, make_position, make_profile, make_trend
from fastapi.testclient import TestClient

from forexbot.__main__ import main
from forexbot.api import create_app
from forexbot.backtest import run_backtest
from forexbot.broker import close_position, open_position
from forexbot.engine import try_entry
from forexbot.instruments import get_instrument
from forexbot.metrics import r_multiple, risk_usd, trade_stats
from forexbot.models import ClosedTrade, Profile, Side
from forexbot.performance import (
    JOURNAL_COLUMNS,
    exit_category,
    journal_rows,
    performance_report,
    realized_equity_curve,
    reliability_message,
)
from forexbot.providers import SyntheticProvider
from forexbot.service import BotService
from forexbot.store import JsonProfileRepository

API_KEY = "cle-de-test-tres-longue-123"


def profile_with_trades(results: list[tuple[str, float, str]]) -> Profile:
    """results = (symbole, prix de sortie, raison) ; achats de 0,5 lot à 1,1000 avec stop 1,0980 (1 R = 100 $)."""
    profile = make_profile(initial_balance=10_000.0, balance=10_000.0)
    for i, (symbol, exit_price, reason) in enumerate(results):
        profile, position = open_position(profile, symbol, Side.BUY, 0.5, 1.1000, 1.0980, 1.1100, T0)
        profile, _ = close_position(profile, position.id, exit_price, reason, f"2026-01-0{i + 1}T00:00:00+00:00")
    return profile


class TestRMultiple:
    def test_risk_and_r_multiple(self) -> None:
        position = make_position(lots=0.5)  # entrée 1,1000, stop 1,0980 : 20 pips x 0,5 lot = 100 $
        assert risk_usd(position) == pytest.approx(100.0)
        assert r_multiple(ClosedTrade(position, 1.1040, T0, 200.0, "objectif")) == pytest.approx(2.0)
        assert r_multiple(ClosedTrade(position, 1.0980, T0, -100.0, "stop")) == pytest.approx(-1.0)

    def test_r_multiple_none_without_risk(self) -> None:
        position = make_position(initial_stop=1.1000)
        assert r_multiple(ClosedTrade(position, 1.1, T0, 0.0, "x")) is None

    def test_trade_stats_expectancy(self) -> None:
        profile = profile_with_trades([("EURUSD", 1.1040, "objectif"), ("EURUSD", 1.0980, "stop-loss touché")])
        stats = trade_stats(profile.history)
        assert stats.expectancy_usd == pytest.approx(50.0)
        assert stats.avg_r == pytest.approx(0.5)


class TestPerformanceReport:
    def test_report_groups_by_symbol_and_exit(self) -> None:
        profile = profile_with_trades([
            ("EURUSD", 1.1040, "objectif atteint à 1.10400"),
            ("EURUSD", 1.0980, "stop-loss touché à 1.09800"),
            ("GBPUSD", 1.1020, "stop suiveur touché à 1.10200"),
        ])
        report = performance_report(profile)
        assert report.stats.trades == 3
        assert set(report.by_symbol) == {"EURUSD", "GBPUSD"}
        assert report.by_symbol["EURUSD"].trades == 2
        assert set(report.by_exit) == {"objectif atteint", "stop-loss", "stop suiveur"}
        assert report.return_pct == pytest.approx(2.0)
        assert report.max_drawdown_pct > 0
        assert report.first_trade_at < report.last_trade_at
        assert "trop peu" in report.reliability

    def test_empty_report(self) -> None:
        report = performance_report(make_profile())
        assert report.stats.trades == 0 and report.first_trade_at is None
        assert "Aucun trade" in report.reliability

    @pytest.mark.parametrize(("reason", "label"), [
        ("stop suiveur touché", "stop suiveur"), ("stop 1.1 franchi (cours actuel)", "stop-loss"),
        ("objectif 1.2 dépassé", "objectif atteint"), ("retournement : tendance BAISSIER", "retournement de tendance"),
        ("gain de 2 R : on encaisse", "prise de bénéfices (essoufflement)"),
        ("position qui stagne depuis 130 bougies", "position qui stagne"),
        ("fermée par MT5 (stop ou objectif)", "fermée par MT5"), ("clôture en fin de backtest", "fin de backtest"),
        ("manuel", "autre"),
    ])
    def test_exit_category(self, reason: str, label: str) -> None:
        assert exit_category(reason) == label

    @pytest.mark.parametrize(("trades", "word"), [(0, "Aucun"), (10, "trop peu"), (50, "indicative"), (150, "fiable")])
    def test_reliability(self, trades: int, word: str) -> None:
        assert word in reliability_message(trades)

    def test_realized_equity_curve(self) -> None:
        profile = profile_with_trades([("EURUSD", 1.1040, "x"), ("EURUSD", 1.0980, "y")])
        assert realized_equity_curve(profile) == pytest.approx([10_000.0, 10_200.0, 10_100.0])


class TestJournal:
    def test_rows_include_entry_context(self) -> None:
        profile, position, _ = try_entry(make_profile(), make_trend(score=70, rsi=52.0, adx=31.0))
        assert position is not None and position.entry_score == 70
        profile, _ = close_position(profile, position.id, position.take_profit, "objectif atteint", T0)
        row = journal_rows(profile)[0]
        assert set(row) == set(JOURNAL_COLUMNS)
        assert row["score_entree"] == 70 and row["rsi_entree"] == 52.0 and row["adx_entree"] == 31.0
        assert row["type_sortie"] == "objectif atteint"
        assert row["resultat_r"] == pytest.approx(2.0, abs=0.01)

    def test_cli_journal_csv_and_performance(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
        repo = JsonProfileRepository(tmp_path / "profils")
        repo.save(profile_with_trades([("EURUSD", 1.1040, "objectif")]))
        monkeypatch.setenv("FOREXBOT_DATA_DIR", str(tmp_path / "profils"))
        target = tmp_path / "journal.csv"
        assert main(["--provider", "synthetic", "journal", "--profile", "test", "--csv", str(target)]) == 0
        with target.open(encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle, delimiter=";"))
        assert rows[0]["symbole"] == "EURUSD" and rows[0]["resultat_usd"] == "200.0"
        assert main(["--provider", "synthetic", "performance"]) == 0
        assert '"profile_id": "test"' in capsys.readouterr().out


class TestBacktestCosts:
    def test_costs_reduce_result(self) -> None:
        candles = SyntheticProvider(seed=3).get_candles("EURUSD", "H1", 800)
        with_costs = run_backtest("EURUSD", candles, "H1")
        without = run_backtest("EURUSD", candles, "H1", include_costs=False)
        assert with_costs.costs_included and not without.costs_included
        assert with_costs.final_balance < without.final_balance

    def test_spread_price(self) -> None:
        assert get_instrument("EURUSD").spread_price == pytest.approx(0.0001)
        assert get_instrument("XAUUSD").spread_price == pytest.approx(0.30)


def test_api_performance_and_journal(tmp_path: Path) -> None:
    repo = JsonProfileRepository(tmp_path)
    repo.save(profile_with_trades([("EURUSD", 1.1040, "objectif")]))
    client = TestClient(create_app(BotService(repo, SyntheticProvider(), "H1", 400), API_KEY),
                        headers={"X-API-Key": API_KEY})
    data = client.get("/performance").json()["data"]
    assert data["profiles"][0]["stats"]["avg_r"] == pytest.approx(2.0)
    assert client.get("/profiles/test/performance").json()["data"]["by_symbol"]["EURUSD"]["trades"] == 1
    assert client.get("/profiles/test/journal").json()["data"][0]["resultat_usd"] == 200.0
    assert client.get("/profiles/absent/journal").status_code == 404
    backtest = client.post("/backtest", json={"symbol": "EURUSD", "candles": 600, "include_costs": False})
    assert backtest.json()["data"]["costs_included"] is False
