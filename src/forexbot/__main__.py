"""Ligne de commande : python -m forexbot <commande>.

  serve                 lance l'API (port 8010 par défaut)
  cycle                 lance un cycle d'analyse sur tous les profils
  trend EURUSD          tendance actuelle d'un instrument
  backtest EURUSD       rejoue la stratégie sur l'historique
  demo                  crée deux profils de démonstration
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from forexbot.models import RiskSettings
from forexbot.providers import TIMEFRAMES
from forexbot.service import BotService, to_jsonable
from forexbot.settings import build_service, load_settings

DEMO_PROFILES = (
    ("prudent", "Profil prudent", 5_000.0, ["EURUSD", "GBPUSD", "USDJPY"],
     RiskSettings(risk_per_trade_pct=0.5, max_open_positions=2, min_trend_score=50)),
    ("dynamique", "Profil dynamique", 10_000.0, ["EURUSD", "XAUUSD", "AUDUSD", "USDCAD"],
     RiskSettings(risk_per_trade_pct=1.5, max_open_positions=4, min_trend_score=35)),
)


def _emit(data: object) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(json.dumps(to_jsonable(data), ensure_ascii=False, indent=2) + "\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="forexbot", description="Bot IA Forex — simulation uniquement")
    parser.add_argument("--provider", help="yahoo, mt5, csv ou synthetic (sinon FOREXBOT_PROVIDER)")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="lancer l'API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8010)
    sub.add_parser("cycle", help="analyser tous les profils")
    trend = sub.add_parser("trend", help="tendance d'un instrument")
    trend.add_argument("symbol")
    trend.add_argument("--timeframe", choices=TIMEFRAMES)
    backtest = sub.add_parser("backtest", help="backtest d'un instrument")
    backtest.add_argument("symbol")
    backtest.add_argument("--timeframe", choices=TIMEFRAMES)
    backtest.add_argument("--candles", type=int, default=1500)
    backtest.add_argument("--full", action="store_true", help="inclure la liste des trades et la courbe")
    sub.add_parser("demo", help="créer les profils de démonstration")
    sub.add_parser("mt5-check", help="vérifier la connexion au compte DÉMO MetaTrader 5")
    mt5_profile = sub.add_parser("mt5-profile", help="créer un profil qui passe ses ordres sur le compte démo MT5")
    mt5_profile.add_argument("--id", default="mt5-demo")
    mt5_profile.add_argument("--watchlist", default="EURUSD,USDJPY,XAUUSD")
    mt5_profile.add_argument("--risk", type=float, default=0.5, help="%% du capital risqué par trade")
    return parser


def _service(provider_name: str | None) -> BotService:
    return build_service(load_settings(require_api_key=False), provider_name)


def main(argv: Sequence[str] | None = None) -> int:
    from dotenv import load_dotenv

    load_dotenv()
    args = _parser().parse_args(argv)
    if args.command == "serve":
        import uvicorn

        uvicorn.run("forexbot.api:create_app_from_env", factory=True, host=args.host, port=args.port)
        return 0

    service = _service(args.provider)
    if args.command == "cycle":
        _emit(service.run_cycle())
    elif args.command == "trend":
        _emit(service.trend(args.symbol, args.timeframe))
    elif args.command == "backtest":
        result = service.backtest(args.symbol, args.timeframe or service.timeframe, args.candles,
                                  RiskSettings(), 10_000.0)
        data = to_jsonable(result)
        if not args.full:
            data = {k: v for k, v in data.items() if k not in ("trades", "equity_curve")}
        _emit(data)
    elif args.command == "demo":
        created = []
        for pid, name, balance, watchlist, risk in DEMO_PROFILES:
            if not service.repository.exists(pid):
                created.append(service.create_profile(pid, name, balance, watchlist, risk))
        _emit({"created": [p.id for p in created], "profiles": [p.id for p in service.repository.find_all()]})
    elif args.command == "mt5-check":
        _emit(service.mt5_account())
    elif args.command == "mt5-profile":
        account = service.mt5_account()
        profile = service.create_profile(args.id, f"Compte démo MT5 {account.login}", account.balance,
                                         args.watchlist.split(","), RiskSettings(risk_per_trade_pct=args.risk),
                                         mt5_demo=True)
        result = {"profil": profile.id, "capital": account.balance, "devise": account.currency,
                  "serveur": account.server, "paires": profile.watchlist}
        if account.currency != "USD":
            result["attention"] = (f"Compte en {account.currency} : le bot compte ses gains en USD, "
                                   "les montants différeront légèrement de ceux de MT5.")
        _emit(result)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError) as exc:
        sys.stderr.write(f"Erreur : {exc}\n")
        sys.exit(1)
