"""Indicateurs techniques (fonctions pures sur des séries pandas).

Les moyennes de Wilder (RSI, ATR, ADX) utilisent un lissage exponentiel
alpha = 1 / période, comme dans MetaTrader.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

REQUIRED_COLUMNS = ("open", "high", "low", "close")
EMA_FAST = 20
EMA_SLOW = 50
EMA_LONG = 200
RSI_PERIOD = 14
ATR_PERIOD = 14
ADX_PERIOD = 14
SLOPE_LOOKBACK = 10


def ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def wilder(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(alpha=1.0 / period, adjust=False).mean()


def rsi(close: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    delta = close.diff().fillna(0.0)
    gain = wilder(delta.clip(lower=0.0), period)
    loss = wilder(-delta.clip(upper=0.0), period)
    rs = gain / loss.replace(0.0, np.nan)
    values = 100.0 - 100.0 / (1.0 + rs)
    no_loss = np.where(gain > 0, 100.0, 50.0)
    return values.fillna(pd.Series(no_loss, index=close.index))


def true_range(candles: pd.DataFrame) -> pd.Series:
    prev_close = candles["close"].shift(1)
    ranges = pd.concat(
        [
            candles["high"] - candles["low"],
            (candles["high"] - prev_close).abs(),
            (candles["low"] - prev_close).abs(),
        ],
        axis=1,
    )
    return ranges.max(axis=1, skipna=True)


def atr(candles: pd.DataFrame, period: int = ATR_PERIOD) -> pd.Series:
    return wilder(true_range(candles), period)


def macd_histogram(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.Series:
    macd_line = ema(close, fast) - ema(close, slow)
    return macd_line - ema(macd_line, signal)


def adx(candles: pd.DataFrame, period: int = ADX_PERIOD) -> pd.Series:
    up_move = candles["high"].diff()
    down_move = -candles["low"].diff()
    plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0).fillna(0.0)
    minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0).fillna(0.0)
    smoothed_tr = wilder(true_range(candles), period).replace(0.0, np.nan)
    plus_di = 100.0 * wilder(plus_dm, period) / smoothed_tr
    minus_di = 100.0 * wilder(minus_dm, period) / smoothed_tr
    di_sum = (plus_di + minus_di).replace(0.0, np.nan)
    dx = (100.0 * (plus_di - minus_di).abs() / di_sum).fillna(0.0)
    return wilder(dx, period)


def validate_candles(candles: pd.DataFrame) -> None:
    missing = [c for c in REQUIRED_COLUMNS if c not in candles.columns]
    if missing:
        raise ValueError(f"Colonnes manquantes dans les bougies : {missing}")
    if candles[list(REQUIRED_COLUMNS)].isna().any().any():
        raise ValueError("Les bougies contiennent des valeurs manquantes")
    if not candles.index.is_monotonic_increasing:
        raise ValueError("Les bougies doivent être triées par date croissante")


def compute_indicators(candles: pd.DataFrame) -> pd.DataFrame:
    """Calcule tous les indicateurs utilisés par l'analyse de tendance."""
    validate_candles(candles)
    close = candles["close"]
    ema_slow = ema(close, EMA_SLOW)
    atr_values = atr(candles)
    return pd.DataFrame(
        {
            "open": candles["open"],
            "high": candles["high"],
            "low": candles["low"],
            "close": close,
            "ema_fast": ema(close, EMA_FAST),
            "ema_slow": ema_slow,
            "ema_long": ema(close, EMA_LONG),
            "rsi": rsi(close),
            "atr": atr_values,
            "macd_hist": macd_histogram(close),
            "adx": adx(candles),
            "slope_atr": ((ema_slow - ema_slow.shift(SLOPE_LOOKBACK)) / atr_values.replace(0.0, np.nan)).fillna(0.0),
        },
        index=candles.index,
    )
