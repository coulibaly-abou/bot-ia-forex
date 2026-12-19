"""API HTTP du bot (appelée par n8n). Réponses : {"success", "data", "error"}.

Lancement : uvicorn forexbot.api:create_app_from_env --factory --port 8010
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, StringConstraints

from forexbot.models import AlertLevel, PositionNotFoundError, RiskSettings, Side
from forexbot.mt5_broker import Mt5BrokerError, RealAccountRefusedError
from forexbot.performance import journal_rows, performance_report
from forexbot.providers import MAX_COUNT, DataProviderError
from forexbot.service import BotService, to_jsonable, utc_now_iso
from forexbot.settings import MIN_API_KEY_LENGTH, build_service, load_settings
from forexbot.store import ProfileNotFoundError

logger = logging.getLogger(__name__)

RATE_LIMIT_REQUESTS = 120
RATE_LIMIT_WINDOW_S = 60.0
TIMEFRAME_PATTERN = "^(M15|H1|H4|D1)$"


class RiskIn(BaseModel):
    risk_per_trade_pct: float = Field(1.0, gt=0, le=5)
    max_open_positions: int = Field(3, ge=1, le=20)
    atr_stop_mult: float = Field(2.0, ge=0.5, le=10)
    reward_risk: float = Field(2.0, ge=0.5, le=10)
    trailing_atr_mult: float = Field(2.5, ge=0.5, le=10)
    min_trend_score: int = Field(40, ge=10, le=90)
    max_holding_bars: int = Field(120, ge=0, le=10_000)
    max_drawdown_pct: float = Field(10.0, ge=1, le=90)

    def to_settings(self) -> RiskSettings:
        return RiskSettings(**self.model_dump())


class ProfileIn(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    name: str = Field(min_length=1, max_length=80)
    initial_balance: float = Field(gt=0, le=10_000_000)
    watchlist: list[Annotated[str, StringConstraints(min_length=6, max_length=6)]] = Field(min_length=1, max_length=8)
    risk: RiskIn = Field(default_factory=RiskIn)
    mt5_demo: bool = False


class PositionIn(BaseModel):
    symbol: str = Field(min_length=6, max_length=6)
    side: Side
    lots: float = Field(ge=0.01, le=50)
    stop_loss: float | None = Field(default=None, gt=0)
    take_profit: float | None = Field(default=None, gt=0)


class CycleIn(BaseModel):
    profile_ids: list[str] | None = Field(default=None, max_length=50)


class BacktestIn(BaseModel):
    symbol: str = Field(min_length=6, max_length=6)
    timeframe: str | None = Field(default=None, pattern=TIMEFRAME_PATTERN)
    candles: int = Field(1500, ge=300, le=MAX_COUNT)
    initial_balance: float = Field(10_000.0, gt=0, le=10_000_000)
    risk: RiskIn = Field(default_factory=RiskIn)
    include_costs: bool = True


def ok(data: Any) -> dict[str, Any]:
    return {"success": True, "data": to_jsonable(data), "error": None}


def fail(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"success": False, "data": None, "error": message})


class RateLimiter:
    """Fenêtre glissante par adresse IP (le service est local, une protection simple suffit)."""

    def __init__(self, limit: int, window_s: float) -> None:
        self.limit = limit
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, client: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits[client]
            while hits and now - hits[0] > self.window_s:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProfileNotFoundError)
    async def _not_found(_: Request, exc: ProfileNotFoundError) -> JSONResponse:
        return fail(404, f"Profil introuvable : {exc.args[0]}")

    @app.exception_handler(PositionNotFoundError)
    async def _position_not_found(_: Request, exc: PositionNotFoundError) -> JSONResponse:
        return fail(404, str(exc.args[0]))

    @app.exception_handler(RealAccountRefusedError)
    async def _real_account(_: Request, exc: RealAccountRefusedError) -> JSONResponse:
        return fail(403, str(exc))

    @app.exception_handler(Mt5BrokerError)
    async def _mt5_error(_: Request, exc: Mt5BrokerError) -> JSONResponse:
        return fail(503, str(exc))

    @app.exception_handler(DataProviderError)
    async def _data_error(_: Request, exc: DataProviderError) -> JSONResponse:
        return fail(502, str(exc))

    @app.exception_handler(ValueError)
    async def _value_error(_: Request, exc: ValueError) -> JSONResponse:
        return fail(400, str(exc))

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = "; ".join(f"{'.'.join(map(str, e['loc'][1:]))} : {e['msg']}" for e in exc.errors())
        return fail(422, f"Requête invalide : {details}")

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Erreur inattendue", exc_info=exc)
        return fail(500, "Erreur interne du bot (voir les journaux du serveur)")


def create_app(service: BotService, api_key: str) -> FastAPI:
    if len(api_key) < MIN_API_KEY_LENGTH:
        raise ValueError(f"La clé API doit faire au moins {MIN_API_KEY_LENGTH} caractères")
    app = FastAPI(title="Bot IA Forex (simulation)", version="1.0.0")
    limiter = RateLimiter(RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW_S)
    header = APIKeyHeader(name="X-API-Key", auto_error=False)

    @app.middleware("http")
    async def _rate_limit(request: Request, call_next: Any) -> Any:
        client = request.client.host if request.client else "inconnu"
        if not limiter.allow(client):
            return fail(429, "Trop de requêtes, réessaie dans une minute")
        return await call_next(request)

    def require_key(key: str | None = Depends(header)) -> None:
        if key is None or not secrets.compare_digest(key.encode(), api_key.encode()):
            raise PermissionError

    @app.exception_handler(PermissionError)
    async def _forbidden(_: Request, __: PermissionError) -> JSONResponse:
        return fail(401, "Clé API absente ou invalide (en-tête X-API-Key)")

    _register_error_handlers(app)
    secured = [Depends(require_key)]

    @app.get("/health")
    def health() -> dict[str, Any]:
        return ok({"status": "ok", "provider": service.provider.name, "timeframe": service.timeframe,
                   "mode": "simulation"})

    @app.get("/profiles", dependencies=secured)
    def list_profiles() -> dict[str, Any]:
        return ok(service.repository.find_all())

    @app.post("/profiles", dependencies=secured, status_code=201)
    def create_profile(body: ProfileIn) -> dict[str, Any]:
        return ok(service.create_profile(body.id, body.name, body.initial_balance, body.watchlist,
                                         body.risk.to_settings(), body.mt5_demo))

    @app.get("/performance", dependencies=secured)
    def performance_all() -> dict[str, Any]:
        return ok({"generated_at": utc_now_iso(),
                   "profiles": [performance_report(p) for p in service.repository.find_all()]})

    @app.get("/profiles/{profile_id}/performance", dependencies=secured)
    def performance_one(profile_id: str) -> dict[str, Any]:
        return ok(performance_report(service.repository.find_by_id(profile_id)))

    @app.get("/profiles/{profile_id}/journal", dependencies=secured)
    def journal(profile_id: str) -> dict[str, Any]:
        return ok(journal_rows(service.repository.find_by_id(profile_id)))

    @app.get("/mt5/account", dependencies=secured)
    def mt5_account() -> dict[str, Any]:
        return ok(service.mt5_account())

    @app.get("/profiles/{profile_id}", dependencies=secured)
    def get_profile(profile_id: str) -> dict[str, Any]:
        return ok(service.repository.find_by_id(profile_id))

    @app.delete("/profiles/{profile_id}", dependencies=secured)
    def delete_profile(profile_id: str) -> dict[str, Any]:
        service.repository.delete(profile_id)
        return ok({"deleted": profile_id})

    @app.post("/profiles/{profile_id}/reset", dependencies=secured)
    def reset_profile(profile_id: str) -> dict[str, Any]:
        return ok(service.reset_profile(profile_id))

    @app.post("/profiles/{profile_id}/positions", dependencies=secured, status_code=201)
    def add_position(profile_id: str, body: PositionIn) -> dict[str, Any]:
        return ok(service.open_manual_position(profile_id, body.symbol, body.side, body.lots,
                                               body.stop_loss, body.take_profit))

    @app.get("/market/{symbol}/trend", dependencies=secured)
    def market_trend(
        symbol: str, timeframe: str | None = Query(default=None, pattern=TIMEFRAME_PATTERN),
    ) -> dict[str, Any]:
        return ok(service.trend(symbol, timeframe))

    @app.post("/cycle", dependencies=secured)
    def cycle(body: CycleIn | None = None) -> dict[str, Any]:
        reports = service.run_cycle(body.profile_ids if body else None)
        alerts = [a for r in reports for a in r.alerts]
        return ok({
            "generated_at": utc_now_iso(),
            "mode": "simulation",
            "timeframe": service.timeframe,
            "alerts_total": len(alerts),
            "urgent_total": sum(1 for a in alerts if a.level is AlertLevel.URGENT),
            "reports": reports,
        })

    @app.post("/backtest", dependencies=secured)
    def backtest(body: BacktestIn) -> dict[str, Any]:
        result = service.backtest(body.symbol, body.timeframe or service.timeframe, body.candles,
                                  body.risk.to_settings(), body.initial_balance, body.include_costs)
        return ok(result)

    return app


def create_app_from_env() -> FastAPI:
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s : %(message)s")
    settings = load_settings()
    service = build_service(settings)
    logger.info("Bot prêt : données %s, unité %s, profils dans %s",
                settings.provider, settings.timeframe, settings.data_dir)
    return create_app(service, settings.api_key)
