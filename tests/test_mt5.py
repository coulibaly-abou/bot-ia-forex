"""Trading sur compte DÉMO MetaTrader 5 : courtier, garde-fou compte réel, synchronisation, service, API."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import make_position, make_profile, make_trend
from fastapi.testclient import TestClient

from forexbot.api import create_app
from forexbot.engine import CycleReport
from forexbot.metrics import portfolio_snapshot
from forexbot.models import AlertLevel, ClosedTrade, ExitAction, ExitDecision, Side
from forexbot.mt5_broker import (
    MAGIC_NUMBER,
    AccountView,
    Mt5BrokerError,
    Mt5DemoBroker,
    OrderResult,
    RealAccountRefusedError,
    parse_symbol_map,
)
from forexbot.mt5_sync import apply_after_cycle, reconcile_before_cycle
from forexbot.providers import SyntheticProvider
from forexbot.service import BotService
from forexbot.settings import ConfigError, load_settings
from forexbot.store import JsonProfileRepository

API_KEY = "cle-de-test-tres-longue-123"


class FakeMt5:
    """Terminal MetaTrader 5 simulé (mêmes constantes que le vrai paquet)."""

    ACCOUNT_TRADE_MODE_DEMO, ACCOUNT_TRADE_MODE_CONTEST, ACCOUNT_TRADE_MODE_REAL = 0, 1, 2
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    TRADE_RETCODE_DONE, TRADE_RETCODE_PLACED = 10009, 10008
    ORDER_TIME_GTC, DEAL_ENTRY_OUT = 0, 1

    def __init__(self, trade_mode: int = 0, filling_mode: int = 2, retcode: int = 10009) -> None:
        self.trade_mode = trade_mode
        self.filling_mode = filling_mode
        self.retcode = retcode
        self.requests: list[dict] = []
        self.positions: dict[int, SimpleNamespace] = {}
        self.deals: list[SimpleNamespace] = []
        self.next_ticket = 1000
        self.known_symbols = {"EURUSD", "USDJPY", "GOLD"}
        self.connected = True

    def initialize(self) -> bool:
        return self.connected

    def shutdown(self) -> None:
        return None

    def last_error(self) -> tuple[int, str]:
        return (1, "erreur simulée")

    def account_info(self) -> SimpleNamespace:
        return SimpleNamespace(login=123456, server="Courtier-Demo", currency="USD", balance=10_000.0,
                               equity=10_050.0, trade_mode=self.trade_mode)

    def symbol_select(self, name: str, _: bool) -> bool:
        return name in self.known_symbols

    def symbol_info(self, name: str) -> SimpleNamespace:
        digits = 2 if name == "GOLD" else 5
        return SimpleNamespace(volume_min=0.01, volume_max=50.0, volume_step=0.01, digits=digits,
                               filling_mode=self.filling_mode)

    def symbol_info_tick(self, name: str) -> SimpleNamespace:
        return SimpleNamespace(bid=1.10000, ask=1.10010)

    def order_send(self, request: dict) -> SimpleNamespace:
        self.requests.append(request)
        if self.retcode != self.TRADE_RETCODE_DONE:
            return SimpleNamespace(retcode=self.retcode, comment="Market closed", order=0, price=0.0, volume=0.0)
        if request["action"] == self.TRADE_ACTION_DEAL and "position" not in request:
            ticket = self.next_ticket
            self.next_ticket += 1
            self.positions[ticket] = SimpleNamespace(ticket=ticket, symbol=request["symbol"], volume=request["volume"],
                                                     type=request["type"], magic=MAGIC_NUMBER)
            return SimpleNamespace(retcode=self.retcode, comment="ok", order=ticket, price=request["price"],
                                   volume=request["volume"])
        if request["action"] == self.TRADE_ACTION_DEAL:
            self.positions.pop(request["position"], None)
        return SimpleNamespace(retcode=self.retcode, comment="ok", order=0, price=request.get("price", 0.0), volume=0.0)

    def positions_get(self, ticket: int | None = None) -> tuple:
        if ticket is None:
            return tuple(self.positions.values())
        return (self.positions[ticket],) if ticket in self.positions else ()

    def history_deals_get(self, position: int) -> tuple:
        return tuple(d for d in self.deals if d.position_id == position)


class FakeBroker:
    """Courtier de test pour la synchronisation (sans terminal)."""

    def __init__(self, fail_open: bool = False, fail_close: bool = False, fail_modify: bool = False) -> None:
        self.tickets: set[int] = set()
        self.closed_prices: dict[int, float] = {}
        self.fail_open, self.fail_close, self.fail_modify = fail_open, fail_close, fail_modify
        self.calls: list[tuple] = []

    def account(self) -> AccountView:
        return AccountView(1, "demo", "USD", 10_000.0, 10_000.0, True)

    def open_tickets(self) -> set[int]:
        return set(self.tickets)

    def closed_price(self, ticket: int) -> float | None:
        return self.closed_prices.get(ticket)

    def open_market(self, symbol: str, side: Side, lots: float, stop: float, target: float) -> OrderResult:
        self.calls.append(("open", symbol))
        if self.fail_open:
            raise Mt5BrokerError("marché fermé")
        self.tickets.add(77)
        return OrderResult(77, 1.1001, lots)

    def close(self, ticket: int) -> float | None:
        self.calls.append(("close", ticket))
        if self.fail_close:
            raise Mt5BrokerError("pas de cotation")
        self.tickets.discard(ticket)
        return 1.1005

    def modify_stops(self, ticket: int, stop: float, target: float) -> None:
        self.calls.append(("modify", ticket, stop))
        if self.fail_modify:
            raise Mt5BrokerError("stop trop proche")


class TestMt5DemoBroker:
    def test_refuses_real_account(self) -> None:
        broker = Mt5DemoBroker(module=FakeMt5(trade_mode=FakeMt5.ACCOUNT_TRADE_MODE_REAL))
        with pytest.raises(RealAccountRefusedError, match="PAS un compte démo"):
            broker.open_market("EURUSD", Side.BUY, 0.1, 1.09, 1.12)

    def test_refuses_contest_account(self) -> None:
        with pytest.raises(RealAccountRefusedError):
            Mt5DemoBroker(module=FakeMt5(trade_mode=FakeMt5.ACCOUNT_TRADE_MODE_CONTEST)).account()

    def test_terminal_closed(self) -> None:
        fake = FakeMt5()
        fake.connected = False
        with pytest.raises(Mt5BrokerError, match="inaccessible"):
            Mt5DemoBroker(module=fake).account()

    def test_no_account_logged_in(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeMt5()
        monkeypatch.setattr(fake, "account_info", lambda: None)
        with pytest.raises(Mt5BrokerError, match="Aucun compte"):
            Mt5DemoBroker(module=fake).account()

    def test_account_view(self) -> None:
        account = Mt5DemoBroker(module=FakeMt5()).account()
        assert account.is_demo and account.login == 123456 and account.balance == 10_000.0

    def test_open_market_buy_request(self) -> None:
        fake = FakeMt5()
        result = Mt5DemoBroker(module=fake).open_market("EURUSD", Side.BUY, 0.123, 1.0912345, 1.1212345)
        request = fake.requests[-1]
        assert request["type"] == fake.ORDER_TYPE_BUY
        assert request["price"] == 1.10010  # achat au prix ask
        assert request["volume"] == pytest.approx(0.12)
        assert request["sl"] == 1.09123 and request["tp"] == 1.12123
        assert request["magic"] == MAGIC_NUMBER
        assert request["type_filling"] == fake.ORDER_FILLING_IOC
        assert result.ticket == 1000 and result.price == 1.10010 and result.volume == pytest.approx(0.12)

    def test_open_market_sell_uses_bid_and_symbol_map(self) -> None:
        fake = FakeMt5(filling_mode=1)
        broker = Mt5DemoBroker({"XAUUSD": "GOLD"}, module=fake)
        broker.open_market("XAUUSD", Side.SELL, 0.05, 2400.0, 2300.0)
        assert fake.requests[-1]["symbol"] == "GOLD"
        assert fake.requests[-1]["price"] == 1.10000
        assert fake.requests[-1]["type_filling"] == fake.ORDER_FILLING_FOK

    def test_filling_return_when_no_flag(self) -> None:
        fake = FakeMt5(filling_mode=0)
        assert Mt5DemoBroker.filling_type(fake, fake.symbol_info("EURUSD")) == fake.ORDER_FILLING_RETURN

    def test_suffix_and_unknown_symbol(self) -> None:
        broker = Mt5DemoBroker(suffix=".m", module=FakeMt5())
        assert broker.broker_symbol("eurusd") == "EURUSD.m"
        with pytest.raises(Mt5BrokerError, match="introuvable"):
            broker.open_market("EURUSD", Side.BUY, 0.1, 1.09, 1.12)

    def test_volume_is_clamped(self) -> None:
        info = SimpleNamespace(volume_min=0.1, volume_max=1.0, volume_step=0.1)
        assert Mt5DemoBroker.round_volume(info, 0.04) == 0.1
        assert Mt5DemoBroker.round_volume(info, 5.0) == 1.0
        assert Mt5DemoBroker.round_volume(info, 0.26) == pytest.approx(0.3)

    def test_rejected_order(self) -> None:
        with pytest.raises(Mt5BrokerError, match="Market closed"):
            Mt5DemoBroker(module=FakeMt5(retcode=10018)).open_market("EURUSD", Side.BUY, 0.1, 1.09, 1.12)

    def test_no_response(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeMt5()
        monkeypatch.setattr(fake, "order_send", lambda request: None)
        with pytest.raises(Mt5BrokerError, match="aucune réponse"):
            Mt5DemoBroker(module=fake).open_market("EURUSD", Side.BUY, 0.1, 1.09, 1.12)

    def test_market_closed_no_tick(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeMt5()
        monkeypatch.setattr(fake, "symbol_info_tick", lambda name: SimpleNamespace(bid=0.0, ask=0.0))
        with pytest.raises(Mt5BrokerError, match="cotation"):
            Mt5DemoBroker(module=fake).open_market("EURUSD", Side.BUY, 0.1, 1.09, 1.12)

    def test_close_modify_and_tickets(self) -> None:
        fake = FakeMt5()
        broker = Mt5DemoBroker(module=fake)
        ticket = broker.open_market("EURUSD", Side.BUY, 0.1, 1.09, 1.12).ticket
        fake.positions[999] = SimpleNamespace(ticket=999, symbol="EURUSD", volume=1, type=0, magic=1)  # pas au bot
        assert broker.open_tickets() == {ticket}
        broker.modify_stops(ticket, 1.095, 1.12)
        assert fake.requests[-1]["action"] == fake.TRADE_ACTION_SLTP and fake.requests[-1]["sl"] == 1.095
        assert broker.close(ticket) == 1.10000  # un achat se ferme au bid
        assert fake.requests[-1]["type"] == fake.ORDER_TYPE_SELL and fake.requests[-1]["position"] == ticket
        assert broker.close(ticket) is None
        with pytest.raises(Mt5BrokerError, match="introuvable"):
            broker.modify_stops(ticket, 1.095, 1.12)

    def test_closed_price_from_history(self) -> None:
        fake = FakeMt5()
        fake.deals = [SimpleNamespace(position_id=5, entry=0, price=1.1),
                      SimpleNamespace(position_id=5, entry=1, price=1.0950)]
        broker = Mt5DemoBroker(module=fake)
        assert broker.closed_price(5) == 1.0950
        assert broker.closed_price(6) is None

    def test_parse_symbol_map(self) -> None:
        assert parse_symbol_map("xauusd=GOLD; EURUSD = EURUSD.m,") == {"XAUUSD": "GOLD", "EURUSD": "EURUSD.m"}
        assert parse_symbol_map(None) == {}
        with pytest.raises(ValueError):
            parse_symbol_map("GOLD")

    def test_settings_mt5(self) -> None:
        settings = load_settings({"FOREXBOT_MT5_SYMBOLS": "XAUUSD=GOLD", "FOREXBOT_MT5_SUFFIX": " .m "},
                                 require_api_key=False)
        assert settings.mt5_symbols == {"XAUUSD": "GOLD"} and settings.mt5_suffix == ".m"
        with pytest.raises(ConfigError):
            load_settings({"FOREXBOT_MT5_SYMBOLS": "XAU"}, require_api_key=False)


def _report(profile, **overrides) -> CycleReport:
    base = CycleReport(profile.id, profile.name, "D1", portfolio_snapshot(profile, {}), (make_trend(),),
                       (), (), (), (), ())
    return replace(base, **overrides)


class TestSync:
    def test_reconcile_closes_positions_closed_by_mt5(self) -> None:
        broker = FakeBroker()
        broker.closed_prices[42] = 1.0980
        profile = make_profile(positions=(make_position(broker_ticket=42),))
        synced, alerts = reconcile_before_cycle(profile, broker, "2026-01-02T00:00:00+00:00")
        assert synced.positions == ()
        assert synced.history[0].exit_price == 1.0980
        assert alerts[0].level is AlertLevel.URGENT

    def test_reconcile_keeps_open_and_unknown(self) -> None:
        broker = FakeBroker()
        broker.tickets.add(42)
        profile = make_profile(positions=(make_position(broker_ticket=42), make_position(id="B", broker_ticket=43)))
        synced, alerts = reconcile_before_cycle(profile, broker, "2026-01-02T00:00:00+00:00")
        assert len(synced.positions) == 2
        assert "introuvable" in alerts[0].message

    def test_reconcile_without_tickets_does_nothing(self) -> None:
        profile = make_profile(positions=(make_position(),))
        assert reconcile_before_cycle(profile, FakeBroker(), "x") == (profile, [])

    def test_apply_opens_and_records_ticket(self) -> None:
        position = make_position()
        profile = make_profile(positions=(position,))
        new_profile, report = apply_after_cycle(profile, _report(profile, opened=(position,)), FakeBroker())
        assert new_profile.positions[0].broker_ticket == 77
        assert new_profile.positions[0].entry_price == 1.1001
        assert any("ticket 77" in a.message for a in report.alerts)

    def test_apply_drops_position_when_order_refused(self) -> None:
        position = make_position()
        profile = make_profile(positions=(position,))
        new_profile, report = apply_after_cycle(profile, _report(profile, opened=(position,)),
                                                FakeBroker(fail_open=True))
        assert new_profile.positions == ()
        assert report.alerts[-1].level is AlertLevel.URGENT
        assert report.snapshot.open_positions == ()
        assert report.opened == ()

    def test_apply_closes_and_trails(self) -> None:
        trailing = make_position(id="T", broker_ticket=8)
        closed = ClosedTrade(make_position(broker_ticket=9), 1.1, "x", 0.0, "retournement")
        profile = make_profile(positions=(trailing,))
        decision = ExitDecision("T", "EURUSD", ExitAction.TRAIL, "stop", new_stop=1.099)
        broker = FakeBroker()
        apply_after_cycle(profile, _report(profile, closed=(closed,), decisions=(decision,)), broker)
        assert ("close", 9) in broker.calls
        assert ("modify", 8, trailing.stop_loss) in broker.calls

    def test_apply_reports_close_and_modify_failures(self) -> None:
        profile = make_profile(positions=(make_position(id="T", broker_ticket=8),))
        closed = ClosedTrade(make_position(broker_ticket=9), 1.1, "x", 0.0, "retournement")
        decision = ExitDecision("T", "EURUSD", ExitAction.TRAIL, "stop", new_stop=1.099)
        _, report = apply_after_cycle(profile, _report(profile, closed=(closed,), decisions=(decision,)),
                                      FakeBroker(fail_close=True, fail_modify=True))
        messages = " ".join(a.message for a in report.alerts)
        assert "COUPE À LA MAIN" in messages and "Stop MT5 non modifié" in messages


@pytest.fixture
def mt5_service(tmp_path: Path) -> tuple[BotService, FakeMt5]:
    fake = FakeMt5()
    service = BotService(JsonProfileRepository(tmp_path), SyntheticProvider(seed=5), "H1", 400,
                         Mt5DemoBroker(module=fake))
    return service, fake


class TestServiceAndApi:
    def test_mt5_profile_cycle_sends_orders(self, mt5_service: tuple[BotService, FakeMt5]) -> None:
        service, fake = mt5_service
        service.create_profile("demo", "Démo", 10_000, ["EURUSD", "USDJPY"], make_profile().risk, mt5_demo=True)
        service.open_manual_position("demo", "EURUSD", Side.BUY, 0.1, None, None)
        profile = service.repository.find_by_id("demo")
        assert profile.positions[0].broker_ticket == 1000
        assert fake.requests[0]["symbol"] == "EURUSD"
        report = service.run_cycle()[0]
        assert not any("MT5 indisponible" in a.message for a in report.alerts)

    def test_cycle_frozen_when_terminal_down(self, mt5_service: tuple[BotService, FakeMt5]) -> None:
        service, fake = mt5_service
        service.create_profile("demo", "Démo", 10_000, ["EURUSD"], make_profile().risk, mt5_demo=True)
        before = service.repository.find_by_id("demo")
        fake.connected = False
        report = service.run_cycle()[0]
        assert report.opened == () and report.closed == ()
        assert "MT5 indisponible" in report.alerts[0].message
        assert service.repository.find_by_id("demo") == before

    def test_manual_position_refused_by_broker(self, mt5_service: tuple[BotService, FakeMt5]) -> None:
        service, fake = mt5_service
        service.create_profile("demo", "Démo", 10_000, ["EURUSD"], make_profile().risk, mt5_demo=True)
        fake.retcode = 10018
        with pytest.raises(Mt5BrokerError):
            service.open_manual_position("demo", "EURUSD", Side.BUY, 0.1, None, None)
        assert service.repository.find_by_id("demo").positions == ()

    def test_reset_refused_with_open_mt5_positions(self, mt5_service: tuple[BotService, FakeMt5]) -> None:
        service, _ = mt5_service
        service.create_profile("demo", "Démo", 10_000, ["EURUSD"], make_profile().risk, mt5_demo=True)
        service.open_manual_position("demo", "EURUSD", Side.BUY, 0.1, None, None)
        with pytest.raises(ValueError, match="ferme-les"):
            service.reset_profile("demo")

    def test_service_without_broker(self, tmp_path: Path) -> None:
        service = BotService(JsonProfileRepository(tmp_path), SyntheticProvider(), "H1", 400)
        with pytest.raises(Mt5BrokerError, match="Aucun courtier"):
            service.mt5_account()

    def test_api_mt5_endpoints(self, tmp_path: Path) -> None:
        fake = FakeMt5()
        service = BotService(JsonProfileRepository(tmp_path), SyntheticProvider(seed=5), "H1", 400,
                             Mt5DemoBroker(module=fake))
        client = TestClient(create_app(service, API_KEY), headers={"X-API-Key": API_KEY})
        assert client.get("/mt5/account").json()["data"]["is_demo"] is True
        body = {"id": "demo", "name": "Démo", "initial_balance": 10_000, "watchlist": ["EURUSD"], "mt5_demo": True}
        assert client.post("/profiles", json=body).status_code == 201
        fake.trade_mode = FakeMt5.ACCOUNT_TRADE_MODE_REAL
        assert client.get("/mt5/account").status_code == 403
        fake.trade_mode = FakeMt5.ACCOUNT_TRADE_MODE_DEMO
        fake.connected = False
        assert client.get("/mt5/account").status_code == 503
