"""Stockage, fournisseurs de données, configuration, service et API HTTP."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from conftest import make_position, make_profile
from fastapi.testclient import TestClient

from forexbot.api import RateLimiter, create_app
from forexbot.models import ClosedTrade, Side
from forexbot.providers import (
    CsvProvider,
    DataProviderError,
    MT5Provider,
    SyntheticProvider,
    YahooProvider,
    build_provider,
    fetch_all,
    normalize,
)
from forexbot.service import BotService, to_jsonable
from forexbot.settings import ConfigError, load_settings
from forexbot.store import JsonProfileRepository, ProfileNotFoundError, profile_from_dict, profile_to_dict

API_KEY = "cle-de-test-tres-longue-123"


class TestStore:
    def test_round_trip_with_positions_and_history(self, tmp_path: Path) -> None:
        position = make_position()
        profile = make_profile(positions=(position,),
                               history=(ClosedTrade(make_position(side=Side.SELL), 1.09, "2026-01-02", 10.0, "x"),))
        repo = JsonProfileRepository(tmp_path)
        repo.save(profile)
        assert repo.find_by_id("test") == profile
        assert profile_from_dict(profile_to_dict(profile)) == profile

    def test_find_all_and_delete(self, tmp_path: Path) -> None:
        repo = JsonProfileRepository(tmp_path)
        repo.save(make_profile(id="a"))
        repo.save(make_profile(id="b"))
        assert [p.id for p in repo.find_all()] == ["a", "b"]
        repo.delete("a")
        assert not repo.exists("a")
        with pytest.raises(ProfileNotFoundError):
            repo.delete("a")
        with pytest.raises(ProfileNotFoundError):
            repo.find_by_id("a")

    @pytest.mark.parametrize("bad_id", ["../secret", "A", "", "x" * 41, "a/b"])
    def test_rejects_unsafe_ids(self, tmp_path: Path, bad_id: str) -> None:
        with pytest.raises(ValueError):
            JsonProfileRepository(tmp_path).find_by_id(bad_id)


class TestProviders:
    def test_synthetic_is_reproducible_and_valid(self) -> None:
        first = SyntheticProvider(seed=1).get_candles("EURUSD", "H4", 300)
        second = SyntheticProvider(seed=1).get_candles("EURUSD", "H4", 300)
        pd.testing.assert_frame_equal(first, second)
        assert len(first) == 300
        assert (first["high"] >= first[["open", "close"]].max(axis=1)).all()
        assert (first["low"] <= first[["open", "close"]].min(axis=1)).all()
        assert str(first.index.tz) == "UTC"

    @pytest.mark.parametrize(("symbol", "timeframe", "count"), [("EURGBP", "H1", 10), ("EURUSD", "M1", 10),
                                                                ("EURUSD", "H1", 0), ("EURUSD", "H1", 10_000)])
    def test_rejects_invalid_requests(self, symbol: str, timeframe: str, count: int) -> None:
        with pytest.raises(ValueError):
            SyntheticProvider().get_candles(symbol, timeframe, count)

    def test_normalize_handles_multiindex_and_naive_dates(self) -> None:
        index = pd.date_range("2026-01-01", periods=3, freq="1h")
        columns = pd.MultiIndex.from_product([["Open", "High", "Low", "Close"], ["EURUSD=X"]])
        raw = pd.DataFrame(np.ones((3, 4)), index=index[::-1], columns=columns)
        clean = normalize(raw, 2)
        assert list(clean.columns) == ["open", "high", "low", "close"]
        assert len(clean) == 2 and clean.index.is_monotonic_increasing
        assert str(clean.index.tz) == "UTC"

    def test_normalize_rejects_missing_columns(self) -> None:
        with pytest.raises(DataProviderError):
            normalize(pd.DataFrame({"Close": [1.0]}), 1)

    def test_csv_provider(self, tmp_path: Path) -> None:
        frame = SyntheticProvider().get_candles("EURUSD", "H1", 50)
        frame.rename_axis("time").reset_index().to_csv(tmp_path / "EURUSD_H1.csv", index=False)
        loaded = CsvProvider(tmp_path).get_candles("EURUSD", "H1", 20)
        assert len(loaded) == 20
        with pytest.raises(DataProviderError, match="introuvable"):
            CsvProvider(tmp_path).get_candles("GBPUSD", "H1", 20)
        (tmp_path / "GBPUSD_H1.csv").write_text("a,b\n1,2\n")
        with pytest.raises(DataProviderError, match="time"):
            CsvProvider(tmp_path).get_candles("GBPUSD", "H1", 20)

    def test_yahoo_provider_resamples_h4(self, monkeypatch: pytest.MonkeyPatch) -> None:
        hourly = SyntheticProvider().get_candles("EURUSD", "H1", 80).rename(columns=str.title)
        fake = types.SimpleNamespace(download=lambda *a, **k: hourly)
        monkeypatch.setitem(sys.modules, "yfinance", fake)
        candles = YahooProvider().get_candles("EURUSD", "H4", 10)
        assert len(candles) == 10
        assert (candles.index[1:] - candles.index[:-1]).min() >= pd.Timedelta("4h")

    def test_yahoo_provider_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(download=lambda *a, **k: pd.DataFrame()))
        with pytest.raises(DataProviderError, match="aucune"):
            YahooProvider().get_candles("EURUSD", "H1", 10)

        def boom(*a: object, **k: object) -> None:
            raise ConnectionError("hors ligne")

        monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(download=boom))
        with pytest.raises(DataProviderError, match="indisponible"):
            YahooProvider().get_candles("EURUSD", "H1", 10)

    def test_mt5_provider_with_fake_terminal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        times = np.arange(1_700_000_000, 1_700_000_000 + 3600 * 5, 3600)
        rates = pd.DataFrame({"time": times, "open": 1.1, "high": 1.2, "low": 1.0, "close": 1.15}).to_records()
        fake = types.SimpleNamespace(
            initialize=lambda: True, shutdown=lambda: None, last_error=lambda: (0, "ok"), symbol_select=lambda *a: True,
            copy_rates_from_pos=lambda *a: rates,
            TIMEFRAME_M15=1, TIMEFRAME_H1=2, TIMEFRAME_H4=3, TIMEFRAME_D1=4,
        )
        monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
        assert len(MT5Provider().get_candles("EURUSD", "H1", 5)) == 5
        monkeypatch.setattr(fake, "initialize", lambda: False)
        with pytest.raises(DataProviderError, match="inaccessible"):
            MT5Provider().get_candles("EURUSD", "H1", 5)

    def test_build_provider(self, tmp_path: Path) -> None:
        assert build_provider("synthetic").name == "synthetic"
        assert build_provider("yahoo").name == "yahoo"
        assert build_provider("csv", tmp_path).name == "csv"
        with pytest.raises(ValueError):
            build_provider("csv")
        with pytest.raises(ValueError):
            build_provider("bourse")

    def test_fetch_all_isolates_errors(self) -> None:
        candles, errors = fetch_all(SyntheticProvider(), ["EURUSD", "EURGBP"], "H1", 100)
        assert set(candles) == {"EURUSD"}
        assert "EURGBP" in errors


class TestSettings:
    def test_defaults(self) -> None:
        settings = load_settings({"FOREXBOT_API_KEY": API_KEY})
        assert settings.timeframe == "D1"
        assert settings.provider == "yahoo"
        assert settings.csv_dir is None

    @pytest.mark.parametrize("env", [
        {},
        {"FOREXBOT_API_KEY": "court"},
        {"FOREXBOT_API_KEY": API_KEY, "FOREXBOT_TIMEFRAME": "W1"},
        {"FOREXBOT_API_KEY": API_KEY, "FOREXBOT_CANDLES": "abc"},
        {"FOREXBOT_API_KEY": API_KEY, "FOREXBOT_CANDLES": "10"},
    ])
    def test_invalid_config(self, env: dict[str, str]) -> None:
        with pytest.raises(ConfigError):
            load_settings(env)

    def test_api_key_optional_for_cli(self) -> None:
        assert load_settings({"FOREXBOT_CSV_DIR": "x"}, require_api_key=False).csv_dir == Path("x")


def test_to_jsonable_handles_nan_and_enums() -> None:
    assert to_jsonable({"a": (Side.BUY, float("nan"))}) == {"a": ["BUY", None]}


def test_rate_limiter() -> None:
    limiter = RateLimiter(2, 60)
    assert limiter.allow("ip") and limiter.allow("ip")
    assert not limiter.allow("ip")
    assert limiter.allow("autre")


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    service = BotService(JsonProfileRepository(tmp_path), SyntheticProvider(seed=5), "H1", 400)
    return TestClient(create_app(service, API_KEY), headers={"X-API-Key": API_KEY})


PROFILE = {"id": "alice", "name": "Alice", "initial_balance": 10_000, "watchlist": ["eurusd", "XAUUSD", "EURUSD"]}


class TestApi:
    def test_health_is_public(self, client: TestClient) -> None:
        response = client.get("/health", headers={"X-API-Key": ""})
        assert response.status_code == 200
        assert response.json()["data"]["mode"] == "simulation"

    def test_requires_api_key(self, client: TestClient) -> None:
        for key in ("", "mauvaise-cle"):
            response = client.get("/profiles", headers={"X-API-Key": key})
            assert response.status_code == 401
            assert response.json()["success"] is False

    def test_profile_lifecycle(self, client: TestClient) -> None:
        created = client.post("/profiles", json=PROFILE)
        assert created.status_code == 201
        assert created.json()["data"]["watchlist"] == ["EURUSD", "XAUUSD"]
        assert client.post("/profiles", json=PROFILE).status_code == 400
        assert [p["id"] for p in client.get("/profiles").json()["data"]] == ["alice"]
        assert client.get("/profiles/alice").json()["data"]["balance"] == 10_000
        assert client.delete("/profiles/alice").status_code == 200
        assert client.get("/profiles/alice").status_code == 404

    def test_validation_errors(self, client: TestClient) -> None:
        bad = {**PROFILE, "id": "../x", "initial_balance": -5}
        response = client.post("/profiles", json=bad)
        assert response.status_code == 422
        assert "Requête invalide" in response.json()["error"]
        assert client.post("/profiles", json={**PROFILE, "watchlist": ["EURGBP"]}).status_code == 400

    def test_manual_position_and_cycle(self, client: TestClient) -> None:
        client.post("/profiles", json=PROFILE)
        opened = client.post("/profiles/alice/positions", json={"symbol": "EURUSD", "side": "BUY", "lots": 0.1})
        assert opened.status_code == 201
        position = opened.json()["data"]
        assert position["stop_loss"] < position["entry_price"] < position["take_profit"]
        wrong = client.post("/profiles/alice/positions",
                            json={"symbol": "XAUUSD", "side": "BUY", "lots": 0.1, "stop_loss": 99_999})
        assert wrong.status_code == 400

        cycle = client.post("/cycle", json={})
        assert cycle.status_code == 200
        data = cycle.json()["data"]
        assert data["mode"] == "simulation"
        assert data["reports"][0]["profile_id"] == "alice"
        assert data["alerts_total"] == sum(len(r["alerts"]) for r in data["reports"])
        assert client.post("/cycle", json={"profile_ids": ["inconnu"]}).status_code == 404

        reset = client.post("/profiles/alice/reset").json()["data"]
        assert reset["positions"] == [] and reset["balance"] == 10_000

    def test_market_trend(self, client: TestClient) -> None:
        data = client.get("/market/EURUSD/trend", params={"timeframe": "H4"}).json()["data"]
        assert data["symbol"] == "EURUSD" and data["timeframe"] == "H4"
        assert client.get("/market/EURUSD/trend", params={"timeframe": "X"}).status_code == 422
        assert client.get("/market/EURGBP/trend").status_code == 400

    def test_backtest(self, client: TestClient) -> None:
        response = client.post("/backtest", json={"symbol": "EURUSD", "candles": 600})
        assert response.status_code == 200
        assert response.json()["data"]["bars_tested"] == 400

    def test_provider_failure_is_502(self, tmp_path: Path) -> None:
        service = BotService(JsonProfileRepository(tmp_path), CsvProvider(tmp_path), "H1", 400)
        client = TestClient(create_app(service, API_KEY), headers={"X-API-Key": API_KEY})
        assert client.get("/market/EURUSD/trend").status_code == 502

    def test_unexpected_error_hides_details(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        service = BotService(JsonProfileRepository(tmp_path), SyntheticProvider(), "H1", 400)
        monkeypatch.setattr(service, "run_cycle", lambda *_: (_ for _ in ()).throw(RuntimeError("secret interne")))
        client = TestClient(create_app(service, API_KEY), headers={"X-API-Key": API_KEY},
                            raise_server_exceptions=False)
        response = client.post("/cycle")
        assert response.status_code == 500
        assert "secret" not in response.text


def test_create_app_rejects_short_key(tmp_path: Path) -> None:
    service = BotService(JsonProfileRepository(tmp_path), SyntheticProvider(), "H1", 400)
    with pytest.raises(ValueError):
        create_app(service, "")
