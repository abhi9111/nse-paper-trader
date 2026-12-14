"""NSE market data fetcher powered by Yahoo Finance batched 1m/15m/1d downloads."""

from dataclasses import dataclass
from datetime import datetime
import logging
import time
from typing import Iterable

import pandas as pd
import yfinance as yf

from app.config import IST
from app.market_clock import now_ist

logger = logging.getLogger(__name__)

_CANDLE_CACHE: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_CANDLE_TTL_SECONDS = 30.0
_INTERVAL_PERIOD_MAP = {
    "5m": ("2d", 65),
    "15m": ("5d", 75),
    "1d": ("90d", 65),
}


@dataclass
class SymbolMarketData:
    symbol: str
    price: float
    prev_close: float
    change_pct: float
    intraday_df: pd.DataFrame
    daily_df: pd.DataFrame
    fetched_at: datetime
    quote_time: datetime | None = None


def _extract_ticker_df(raw_df: pd.DataFrame, symbol: str, multi: bool) -> pd.DataFrame:
    """Extract single-symbol OHLCV DataFrame from yfinance download output."""
    if raw_df is None or raw_df.empty:
        return pd.DataFrame()
    if multi:
        if symbol not in raw_df.columns.get_level_values(0):
            return pd.DataFrame()
        df = raw_df[symbol].copy()
    else:
        df = raw_df.copy()

    df = df.dropna(subset=["Close", "High", "Low", "Open"])
    return df


def _index_to_ist(ts) -> datetime:
    dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def fetch_watchlist_data(symbols: Iterable[str]) -> dict[str, SymbolMarketData]:
    """Fetch batched 1m live quotes + 15m intraday and daily OHLCV bars for NSE symbols."""
    symbol_list = list(symbols)
    if not symbol_list:
        return {}

    multi = len(symbol_list) > 1
    try:
        live_1m_raw = yf.download(
            tickers=symbol_list,
            period="1d",
            interval="1m",
            group_by="ticker",
            threads=True,
            progress=False,
            auto_adjust=True,
        )
        intraday_raw = yf.download(
            tickers=symbol_list,
            period="7d",
            interval="15m",
            group_by="ticker",
            threads=True,
            progress=False,
            auto_adjust=True,
        )
        daily_raw = yf.download(
            tickers=symbol_list,
            period="60d",
            interval="1d",
            group_by="ticker",
            threads=True,
            progress=False,
            auto_adjust=True,
        )
    except Exception as exc:
        logger.exception("Failed batched yfinance download: %s", exc)
        return {}

    fetched_at = now_ist()
    result: dict[str, SymbolMarketData] = {}

    for symbol in symbol_list:
        intra = _extract_ticker_df(intraday_raw, symbol, multi)
        daily = _extract_ticker_df(daily_raw, symbol, multi)
        if intra.empty or len(intra) < 30 or daily.empty or len(daily) < 20:
            continue

        live_1m = _extract_ticker_df(live_1m_raw, symbol, multi)
        if not live_1m.empty:
            latest_price = float(live_1m["Close"].iloc[-1])
            quote_time = _index_to_ist(live_1m.index[-1])
        else:
            latest_price = float(intra["Close"].iloc[-1])
            quote_time = _index_to_ist(intra.index[-1])

        if len(daily) >= 2:
            prev_close = float(daily["Close"].iloc[-2])
            last_daily_close = float(daily["Close"].iloc[-1])
            if abs(latest_price - last_daily_close) / max(last_daily_close, 1e-6) < 0.0001:
                prev_close = float(daily["Close"].iloc[-2])
        else:
            prev_close = float(intra["Close"].iloc[0])

        change_pct = ((latest_price - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0

        result[symbol] = SymbolMarketData(
            symbol=symbol,
            price=round(latest_price, 2),
            prev_close=round(prev_close, 2),
            change_pct=round(change_pct, 2),
            intraday_df=intra,
            daily_df=daily,
            fetched_at=fetched_at,
            quote_time=quote_time,
        )

    return result


def fetch_symbol_candles(symbol: str, interval: str = "15m") -> list[dict]:
    """Fetch OHLCV candles for charting with a short in-memory TTL cache."""
    if interval not in _INTERVAL_PERIOD_MAP:
        interval = "15m"
    period, limit = _INTERVAL_PERIOD_MAP[interval]

    cache_key = (symbol, interval)
    now_mono = time.monotonic()
    cached = _CANDLE_CACHE.get(cache_key)
    if cached is not None and (now_mono - cached[0]) < _CANDLE_TTL_SECONDS:
        return cached[1]

    try:
        df = yf.download(
            tickers=symbol,
            period=period,
            interval=interval,
            progress=False,
            auto_adjust=True,
        )
    except Exception as exc:
        logger.exception("Failed candle download for %s (%s): %s", symbol, interval, exc)
        return cached[1] if cached else []

    if df is None or df.empty:
        return cached[1] if cached else []

    # Flatten MultiIndex columns if yfinance returns (Price, Ticker)
    if isinstance(df.columns, pd.MultiIndex):
        df = df.droplevel(1, axis=1)

    df = df.dropna(subset=["Open", "High", "Low", "Close"]).tail(limit)
    candles: list[dict] = []
    for idx, row in df.iterrows():
        ts = _index_to_ist(idx)
        candles.append(
            {
                "time": ts.isoformat(),
                "open": round(float(row["Open"]), 2),
                "high": round(float(row["High"]), 2),
                "low": round(float(row["Low"]), 2),
                "close": round(float(row["Close"]), 2),
                "volume": int(float(row["Volume"])) if "Volume" in row and pd.notna(row["Volume"]) else 0,
            }
        )

    _CANDLE_CACHE[cache_key] = (now_mono, candles)
    return candles
