"""Balanced Swing/Intraday Momentum strategy with VWAP, Nifty regime, and trailing risk rules."""

from dataclasses import dataclass
import numpy as np
import pandas as pd


@dataclass(frozen=True)
class SignalAnalysis:
    symbol: str
    price: float
    change_pct: float
    score: int
    action: str  # "BUY" | "HOLD" | "AVOID"
    rsi_14: float
    ema_20: float
    ema_50: float
    daily_ema_20: float
    vwap: float
    macd_hist: float
    atr_14: float
    volume_ratio: float
    rel_strength: float
    suggested_stop: float
    suggested_target: float
    reasons: list[str]


@dataclass(frozen=True)
class IndexRegime:
    bullish: bool
    label: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    price: float
    change_pct: float
    ema_20: float
    reason: str


def compute_ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def compute_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(50.0)


def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["High"]
    low = df["Low"]
    prev_close = df["Close"].shift(1)
    tr = pd.concat(
        [
            (high - low).abs(),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def compute_macd_hist(series: pd.Series) -> pd.Series:
    ema_fast = compute_ema(series, 12)
    ema_slow = compute_ema(series, 26)
    macd_line = ema_fast - ema_slow
    signal_line = compute_ema(macd_line, 9)
    return macd_line - signal_line


def compute_intraday_vwap(intraday_df: pd.DataFrame) -> float:
    """Compute session VWAP from latest trading date's 15m bars."""
    if intraday_df.empty:
        return 0.0
    if hasattr(intraday_df.index, "date"):
        try:
            latest_date = intraday_df.index[-1].date()
            session_df = intraday_df[intraday_df.index.date == latest_date]
            if session_df.empty:
                session_df = intraday_df.iloc[-25:]
        except Exception:
            session_df = intraday_df.iloc[-25:]
    else:
        session_df = intraday_df.iloc[-25:]

    vol = session_df["Volume"].astype(float)
    total_vol = float(vol.sum())
    if total_vol <= 0:
        return float(session_df["Close"].astype(float).iloc[-1])
    typical = (
        session_df["High"].astype(float)
        + session_df["Low"].astype(float)
        + session_df["Close"].astype(float)
    ) / 3.0
    return float((typical * vol).sum() / total_vol)


def evaluate_index_regime(price: float, change_pct: float, intraday_df: pd.DataFrame) -> IndexRegime:
    """Assess broader Nifty 50 intraday trend before allowing new long entries."""
    close_15m = intraday_df["Close"].astype(float)
    ema20 = float(compute_ema(close_15m, 20).iloc[-1])
    ema50 = float(compute_ema(close_15m, 50).iloc[-1])

    if price >= ema20 and change_pct > -0.60:
        return IndexRegime(
            bullish=True,
            label="BULLISH",
            price=round(price, 2),
            change_pct=round(change_pct, 2),
            ema_20=round(ema20, 2),
            reason=f"Nifty {price:.0f} > 15m EMA20 ({ema20:.0f})",
        )
    if price < ema20 and price < ema50:
        return IndexRegime(
            bullish=False,
            label="BEARISH",
            price=round(price, 2),
            change_pct=round(change_pct, 2),
            ema_20=round(ema20, 2),
            reason=f"Nifty {price:.0f} below 15m EMA20/50 — new buys paused",
        )
    return IndexRegime(
        bullish=False,
        label="NEUTRAL",
        price=round(price, 2),
        change_pct=round(change_pct, 2),
        ema_20=round(ema20, 2),
        reason=f"Nifty {price:.0f} choppy below EMA20 ({ema20:.0f})",
    )


def evaluate_symbol(
    symbol: str,
    price: float,
    change_pct: float,
    intraday_df: pd.DataFrame,
    daily_df: pd.DataFrame,
    index_change_pct: float | None = None,
) -> SignalAnalysis:
    """Score a symbol on trend, VWAP, momentum, pullback structure, RS, and volume."""
    close_15m = intraday_df["Close"].astype(float)
    open_15m = intraday_df["Open"].astype(float)
    vol_15m = intraday_df["Volume"].astype(float)
    close_daily = daily_df["Close"].astype(float)

    ema20_15m = float(compute_ema(close_15m, 20).iloc[-1])
    ema50_15m = float(compute_ema(close_15m, 50).iloc[-1])
    daily_ema20 = float(compute_ema(close_daily, 20).iloc[-1])
    vwap = compute_intraday_vwap(intraday_df)
    rsi_14 = float(compute_rsi(close_15m, 14).iloc[-1])
    macd_hist_series = compute_macd_hist(close_15m)
    macd_hist = float(macd_hist_series.iloc[-1])
    prev_macd_hist = float(macd_hist_series.iloc[-2]) if len(macd_hist_series) >= 2 else macd_hist
    atr_14 = float(compute_atr(intraday_df, 14).iloc[-1])

    recent_vols = vol_15m.iloc[-21:-1]
    avg_vol = float(recent_vols[recent_vols > 0].mean()) if (recent_vols > 0).any() else 1.0
    latest_vol = float(vol_15m.iloc[-1])
    volume_ratio = round(latest_vol / max(avg_vol, 1.0), 2)
    rel_strength = round(change_pct - (index_change_pct or 0.0), 2)

    score = 0
    reasons: list[str] = []

    # 1. Multi-timeframe trend alignment (30 pts)
    if price > daily_ema20:
        score += 15
        reasons.append("Daily uptrend (>20D EMA)")
    if ema20_15m > ema50_15m:
        score += 15
        reasons.append("15m EMA20 > EMA50")

    # 2. Intraday VWAP & relative strength (15 pts)
    above_vwap = price >= vwap
    if above_vwap:
        score += 10
        reasons.append("Above VWAP")
    else:
        reasons.append("Below VWAP")
    if index_change_pct is not None and rel_strength >= 0.30:
        score += 5
        reasons.append(f"Outperforming Nifty (+{rel_strength:.2f}%)")

    # 3. Price structure / non-extended entry (20 pts)
    extension_pct = (price - ema20_15m) / max(ema20_15m, 1e-6)
    if 0.0 <= extension_pct <= 0.018:
        score += 20
        reasons.append("Clean launch near 15m EMA20")
    elif -0.005 <= extension_pct < 0.0 and price >= ema50_15m:
        score += 12
        reasons.append("Testing 15m EMA20 support")
    elif extension_pct > 0.025:
        reasons.append("Extended above EMA20")

    # 4. Momentum confirmation (25 pts)
    if 48.0 <= rsi_14 <= 68.0:
        score += 15
        reasons.append(f"Healthy RSI ({rsi_14:.1f})")
    elif rsi_14 > 72.0:
        score -= 10
        reasons.append(f"Overbought RSI ({rsi_14:.1f})")

    if macd_hist > 0 and macd_hist >= prev_macd_hist:
        score += 10
        reasons.append("Rising MACD momentum")

    # 5. Volume & candle confirmation (10 pts)
    bullish_candle = float(close_15m.iloc[-1]) >= float(open_15m.iloc[-1])
    if bullish_candle:
        score += 5
        reasons.append("Bullish 15m candle")
    if volume_ratio >= 1.20:
        score += 5
        reasons.append(f"Volume surge ({volume_ratio:.2f}x)")

    score = max(0, min(100, score))

    raw_stop_dist = max(1.8 * atr_14, 0.015 * price)
    stop_dist = min(raw_stop_dist, 0.035 * price)
    suggested_stop = round(price - stop_dist, 2)
    suggested_target = round(price + 2.2 * stop_dist, 2)

    if score >= 75 and bullish_candle and price > daily_ema20 and above_vwap:
        action = "BUY"
    elif score >= 45:
        action = "HOLD"
    else:
        action = "AVOID"

    return SignalAnalysis(
        symbol=symbol,
        price=round(price, 2),
        change_pct=round(change_pct, 2),
        score=score,
        action=action,
        rsi_14=round(rsi_14, 1),
        ema_20=round(ema20_15m, 2),
        ema_50=round(ema50_15m, 2),
        daily_ema_20=round(daily_ema20, 2),
        vwap=round(vwap, 2),
        macd_hist=round(macd_hist, 3),
        atr_14=round(atr_14, 2),
        volume_ratio=volume_ratio,
        rel_strength=rel_strength,
        suggested_stop=suggested_stop,
        suggested_target=suggested_target,
        reasons=reasons,
    )


def compute_position_size(
    available_cash: float,
    total_equity: float,
    entry_price: float,
    stop_price: float,
    risk_per_trade_pct: float,
    max_allocation_pct: float,
) -> int:
    """Determine integer NSE share quantity bounded by risk budget and slot cap."""
    if entry_price <= 0 or available_cash < entry_price:
        return 0
    stop_dist = entry_price - stop_price
    if stop_dist <= 0:
        return 0

    risk_budget = total_equity * risk_per_trade_pct
    qty_by_risk = int(risk_budget // stop_dist)

    max_slot_cash = min(available_cash * 0.98, total_equity * max_allocation_pct)
    qty_by_cash = int(max_slot_cash // entry_price)

    qty = min(qty_by_risk, qty_by_cash)
    if qty == 0 and qty_by_cash >= 1 and stop_dist <= risk_budget * 1.25:
        qty = 1
    return max(0, qty)


def compute_trailing_stop(
    entry_price: float,
    initial_stop: float,
    current_stop: float,
    highest_price: float,
) -> float:
    """Ratchet stop-loss upward as trade moves in our favor."""
    initial_risk = entry_price - initial_stop
    if initial_risk <= 0:
        return current_stop

    gain = highest_price - entry_price
    new_stop = current_stop

    if gain >= initial_risk:
        breakeven_plus = round(entry_price * 1.002, 2)
        new_stop = max(new_stop, breakeven_plus)

    if gain >= 1.5 * initial_risk:
        trail_stop = round(highest_price - 1.1 * initial_risk, 2)
        new_stop = max(new_stop, trail_stop)

    return new_stop
