"""Sources de bougies OHLC : Yahoo Finance, MetaTrader 5, CSV ou données synthétiques.

Toutes renvoient un DataFrame [open, high, low, close] indexé par date UTC croissante.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Protocol

import numpy as np
import pandas as pd

from forexbot.instruments import get_instrument

logger = logging.getLogger(__name__)

TIMEFRAMES = ("M15", "H1", "H4", "D1")
MAX_COUNT = 5_000
COLUMNS = ["open", "high", "low", "close"]


class DataProviderError(RuntimeError):
    """Impossible d'obtenir les bougies demandées."""


class MarketDataProvider(Protocol):
    name: str

    def get_candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame: ...


def validate_request(symbol: str, timeframe: str, count: int) -> str:
    instrument = get_instrument(symbol)
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"Unité de temps {timeframe!r} inconnue. Disponibles : {', '.join(TIMEFRAMES)}")
    if not 1 <= count <= MAX_COUNT:
        raise ValueError(f"Nombre de bougies demandé hors limites (1 à {MAX_COUNT})")
    return instrument.symbol


def normalize(frame: pd.DataFrame, count: int) -> pd.DataFrame:
    """Colonnes en minuscules, index UTC trié, lignes incomplètes retirées."""
    if isinstance(frame.columns, pd.MultiIndex):
        frame = frame.copy()
        frame.columns = frame.columns.get_level_values(0)
    renamed = frame.rename(columns=str.lower)
    missing = [c for c in COLUMNS if c not in renamed.columns]
    if missing:
        raise DataProviderError(f"Colonnes absentes dans les données reçues : {missing}")
    clean = renamed[COLUMNS].astype(float).dropna()
    index = pd.DatetimeIndex(clean.index)
    index = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
    clean = clean.set_axis(index).sort_index()
    clean = clean[~clean.index.duplicated(keep="last")]
    return clean.tail(count)


class YahooProvider:
    """Données gratuites de Yahoo Finance (cours indicatifs, léger décalage possible)."""

    name = "yahoo"
    _INTERVALS = {"M15": ("15m", "59d"), "H1": ("60m", "729d"), "H4": ("60m", "729d"), "D1": ("1d", "10y")}

    def get_candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        symbol = validate_request(symbol, timeframe, count)
        import yfinance as yf

        interval, period = self._INTERVALS[timeframe]
        ticker = get_instrument(symbol).yahoo_ticker
        try:
            raw = yf.download(ticker, period=period, interval=interval, progress=False,
                              auto_adjust=False, threads=False)
        except Exception as exc:  # yfinance lève des exceptions variées (réseau, JSON...)
            raise DataProviderError(f"Yahoo Finance indisponible pour {symbol} : {exc}") from exc
        if raw is None or raw.empty:
            raise DataProviderError(f"Yahoo Finance n'a renvoyé aucune donnée pour {symbol} ({ticker})")
        frame = normalize(raw, MAX_COUNT * 4)
        if timeframe == "H4":
            frame = frame.resample("4h", label="left", closed="left").agg(
                {"open": "first", "high": "max", "low": "min", "close": "last"}
            ).dropna()
        return frame.tail(count)


class MT5Provider:
    """Bougies du terminal MetaTrader 5 ouvert sur ce PC (Windows, compte démo conseillé)."""

    name = "mt5"

    def __init__(self, symbol_map: dict[str, str] | None = None, suffix: str = "") -> None:
        self.symbol_map = dict(symbol_map or {})
        self.suffix = suffix

    def get_candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        symbol = validate_request(symbol, timeframe, count)
        broker_name = self.symbol_map.get(symbol, symbol + self.suffix)
        try:
            import MetaTrader5 as mt5
        except ImportError as exc:
            raise DataProviderError("Le paquet MetaTrader5 n'est pas installé (pip install MetaTrader5)") from exc

        if not mt5.initialize():
            raise DataProviderError(f"Terminal MetaTrader 5 inaccessible : {mt5.last_error()}")
        try:
            frames = {"M15": mt5.TIMEFRAME_M15, "H1": mt5.TIMEFRAME_H1,
                      "H4": mt5.TIMEFRAME_H4, "D1": mt5.TIMEFRAME_D1}
            mt5.symbol_select(broker_name, True)
            rates = mt5.copy_rates_from_pos(broker_name, frames[timeframe], 0, count)
            if rates is None or len(rates) == 0:
                raise DataProviderError(f"MT5 n'a renvoyé aucune bougie pour {symbol} : {mt5.last_error()}")
        finally:
            mt5.shutdown()
        frame = pd.DataFrame(rates)
        frame.index = pd.to_datetime(frame["time"], unit="s", utc=True)
        return normalize(frame, count)


class CsvProvider:
    """Fichiers <SYMBOLE>_<UNITE>.csv (colonnes time, open, high, low, close), par ex. exportés de MT5."""

    name = "csv"

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def get_candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        symbol = validate_request(symbol, timeframe, count)
        path = self.directory / f"{symbol}_{timeframe}.csv"
        if not path.is_file():
            raise DataProviderError(f"Fichier introuvable : {path.name}")
        frame = pd.read_csv(path)
        if "time" not in frame.columns:
            raise DataProviderError(f"{path.name} : colonne 'time' absente")
        frame.index = pd.to_datetime(frame["time"], utc=True)
        return normalize(frame, count)


class SyntheticProvider:
    """Marché simulé reproductible (alternance de tendances), pour la démo et les tests hors ligne."""

    name = "synthetic"
    _START_PRICES = {"USDJPY": 150.0, "XAUUSD": 2300.0, "USDCAD": 1.36, "USDCHF": 0.88}
    _STEPS = {"M15": "15min", "H1": "1h", "H4": "4h", "D1": "1D"}

    def __init__(self, seed: int = 7, end: str = "2026-12-18 12:00") -> None:
        self.seed = seed
        self.end = pd.Timestamp(end, tz="UTC")

    def get_candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        symbol = validate_request(symbol, timeframe, count)
        rng = np.random.default_rng(self.seed + sum(map(ord, symbol + timeframe)))
        regime = np.repeat(rng.choice([-1.0, 1.0], size=count // 150 + 1), 150)[:count]
        log_returns = regime * 0.0004 + rng.normal(0.0, 0.0015, count)
        close = self._START_PRICES.get(symbol, 1.10) * np.exp(np.cumsum(log_returns))
        open_ = np.concatenate([[close[0]], close[:-1]])
        spread = np.abs(rng.normal(0.0, 0.0008, count)) * close
        index = pd.date_range(end=self.end.floor(self._STEPS[timeframe]), periods=count,
                              freq=self._STEPS[timeframe], tz="UTC")
        return pd.DataFrame({
            "open": open_,
            "high": np.maximum(open_, close) + spread,
            "low": np.minimum(open_, close) - spread,
            "close": close,
        }, index=index)


def build_provider(name: str, csv_directory: Path | None = None,
                   mt5_symbols: dict[str, str] | None = None, mt5_suffix: str = "") -> MarketDataProvider:
    providers = {
        "yahoo": YahooProvider,
        "synthetic": SyntheticProvider,
    }
    if name == "mt5":
        return MT5Provider(mt5_symbols, mt5_suffix)
    if name == "csv":
        if csv_directory is None:
            raise ValueError("Le fournisseur CSV a besoin d'un dossier (FOREXBOT_CSV_DIR)")
        return CsvProvider(csv_directory)
    if name not in providers:
        raise ValueError(f"Fournisseur de données inconnu : {name!r} (yahoo, mt5, csv, synthetic)")
    return providers[name]()


def fetch_all(
    provider: MarketDataProvider, symbols: list[str], timeframe: str, count: int,
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """Télécharge chaque symbole ; une erreur sur l'un n'empêche pas les autres."""
    candles: dict[str, pd.DataFrame] = {}
    errors: dict[str, str] = {}
    for symbol in symbols:
        try:
            candles[symbol] = provider.get_candles(symbol, timeframe, count)
        except (DataProviderError, ValueError) as exc:
            logger.warning("Données indisponibles pour %s : %s", symbol, exc)
            errors[symbol] = str(exc)
    return candles, errors
