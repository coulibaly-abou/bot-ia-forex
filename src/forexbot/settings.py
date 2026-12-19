"""Configuration lue dans les variables d'environnement (ou le fichier .env)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from forexbot.mt5_broker import parse_symbol_map
from forexbot.providers import MAX_COUNT, TIMEFRAMES

if TYPE_CHECKING:
    from forexbot.service import BotService

MIN_API_KEY_LENGTH = 16
DEFAULT_CANDLES = 400


class ConfigError(RuntimeError):
    """Configuration absente ou invalide."""


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    provider: str
    timeframe: str
    candles: int
    api_key: str
    csv_dir: Path | None
    mt5_symbols: dict[str, str]
    mt5_suffix: str


def load_settings(env: Mapping[str, str] | None = None, require_api_key: bool = True) -> Settings:
    env = os.environ if env is None else env
    api_key = env.get("FOREXBOT_API_KEY", "").strip()
    if require_api_key and len(api_key) < MIN_API_KEY_LENGTH:
        raise ConfigError(
            f"FOREXBOT_API_KEY manquante ou trop courte ({MIN_API_KEY_LENGTH} caractères minimum). "
            "Génère-en une : python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    timeframe = env.get("FOREXBOT_TIMEFRAME", "D1").upper()
    if timeframe not in TIMEFRAMES:
        raise ConfigError(f"FOREXBOT_TIMEFRAME invalide : {timeframe} ({', '.join(TIMEFRAMES)})")
    try:
        candles = int(env.get("FOREXBOT_CANDLES", str(DEFAULT_CANDLES)))
    except ValueError as exc:
        raise ConfigError("FOREXBOT_CANDLES doit être un entier") from exc
    if not 250 <= candles <= MAX_COUNT:
        raise ConfigError(f"FOREXBOT_CANDLES doit être entre 250 et {MAX_COUNT}")
    csv_dir = env.get("FOREXBOT_CSV_DIR")
    try:
        mt5_symbols = parse_symbol_map(env.get("FOREXBOT_MT5_SYMBOLS"))
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    return Settings(
        data_dir=Path(env.get("FOREXBOT_DATA_DIR", "data/profils")),
        provider=env.get("FOREXBOT_PROVIDER", "yahoo").lower(),
        timeframe=timeframe,
        candles=candles,
        api_key=api_key,
        csv_dir=Path(csv_dir) if csv_dir else None,
        mt5_symbols=mt5_symbols,
        mt5_suffix=env.get("FOREXBOT_MT5_SUFFIX", "").strip(),
    )


def build_service(settings: Settings, provider_name: str | None = None) -> BotService:
    """Assemble le service à partir de la configuration (API et ligne de commande)."""
    from forexbot.mt5_broker import Mt5DemoBroker
    from forexbot.providers import build_provider
    from forexbot.service import BotService
    from forexbot.store import JsonProfileRepository

    return BotService(
        JsonProfileRepository(settings.data_dir),
        build_provider(provider_name or settings.provider, settings.csv_dir,
                       settings.mt5_symbols, settings.mt5_suffix),
        settings.timeframe,
        settings.candles,
        Mt5DemoBroker(settings.mt5_symbols, settings.mt5_suffix),
    )
