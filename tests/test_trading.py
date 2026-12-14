"""Unit and integration tests for NSE Paper Trading Simulator."""

from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd

from app.charges import calculate_equity_charges
from app.config import IST, Settings
from app.database import Database
from app.engine import TradingEngine
from app.main import create_app
from app.market_clock import is_entry_window_open, is_nse_market_open, is_simulation_ended
from app.market_data import SymbolMarketData
from app.strategy import compute_position_size, compute_trailing_stop, evaluate_symbol


def _make_trending_df(bars: int = 80, start_price: float = 480.0, step: float = 0.08, last_vol_mult: float = 1.6) -> pd.DataFrame:
    # Realistic oscillating uptrend so RSI stays in 50-65 and MACD turns positive
    closes = []
    for i in range(bars):
        wave = 4.5 * np.sin(i * 0.4)
        closes.append(start_price + i * step + wave)

    # Ensure last 5 bars form a clean upward turn from slightly above EMA20
    base = closes[-6]
    closes[-5] = base - 0.8
    closes[-4] = base - 0.2
    closes[-3] = base + 0.5
    closes[-2] = base + 1.3
    closes[-1] = base + 2.2

    opens = [c - 0.3 for c in closes]
    opens[-1] = closes[-1] - 1.0  # bullish confirmation bar

    highs = [max(o, c) + 0.9 for o, c in zip(opens, closes)]
    lows = [min(o, c) - 0.9 for o, c in zip(opens, closes)]
    vols = [10000.0] * bars
    vols[-1] = 10000.0 * last_vol_mult

    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols}
    )


def test_market_clock_ist_and_deadline():
    sim_end = datetime(2026, 12, 20, 14, 0, tzinfo=IST)

    mon_early = datetime(2026, 12, 14, 9, 20, tzinfo=IST)
    mon_open = datetime(2026, 12, 14, 13, 45, tzinfo=IST)
    mon_late = datetime(2026, 12, 14, 15, 20, tzinfo=IST)
    mon_after = datetime(2026, 12, 14, 15, 35, tzinfo=IST)
    sat_noon = datetime(2026, 12, 19, 12, 0, tzinfo=IST)
    sun_before = datetime(2026, 12, 20, 13, 59, tzinfo=IST)
    sun_exact = datetime(2026, 12, 20, 14, 0, tzinfo=IST)

    assert is_nse_market_open(mon_early) is True
    assert is_entry_window_open(mon_early) is False
    assert is_nse_market_open(mon_open) is True
    assert is_entry_window_open(mon_open) is True
    assert is_entry_window_open(mon_late) is False
    assert is_nse_market_open(mon_after) is False
    assert is_nse_market_open(sat_noon) is False
    assert is_simulation_ended(sim_end, sun_before) is False
    assert is_simulation_ended(sim_end, sun_exact) is True


def test_charges_model():
    buy = calculate_equity_charges("BUY", 4000.0)
    sell = calculate_equity_charges("SELL", 4000.0)
    assert buy.stamp_duty > 0
    assert sell.stamp_duty == 0.0
    assert buy.total > sell.total > 0


def test_strategy_signal_and_sizing():
    intra = _make_trending_df(bars=70, start_price=480.0, step=0.08, last_vol_mult=1.8)
    daily = _make_trending_df(bars=40, start_price=430.0, step=0.6, last_vol_mult=1.2)
    price = float(intra["Close"].iloc[-1])

    sig = evaluate_symbol("ITC.NS", price, 1.4, intra, daily, index_change_pct=0.2)
    assert sig.score >= 75
    assert sig.action == "BUY"
    assert sig.vwap > 0
    assert sig.suggested_stop < sig.price < sig.suggested_target

    qty = compute_position_size(
        available_cash=10000.0,
        total_equity=10000.0,
        entry_price=sig.price,
        stop_price=sig.suggested_stop,
        risk_per_trade_pct=0.02,
        max_allocation_pct=0.40,
    )
    assert qty >= 1
    assert qty * sig.price <= 4000.0


def test_trailing_stop_ratchets_up_only():
    sl1 = compute_trailing_stop(entry_price=500.0, initial_stop=490.0, current_stop=490.0, highest_price=510.0)
    assert sl1 == 501.0  # breakeven + 0.2%
    sl2 = compute_trailing_stop(entry_price=500.0, initial_stop=490.0, current_stop=sl1, highest_price=520.0)
    assert sl2 > sl1
    sl3 = compute_trailing_stop(entry_price=500.0, initial_stop=490.0, current_stop=sl2, highest_price=512.0)
    assert sl3 == sl2


def test_engine_buy_then_take_profit_and_deadline(tmp_path: Path):
    db_file = tmp_path / "test_trader.db"
    sim_end = datetime(2026, 12, 20, 14, 0, tzinfo=IST)
    settings = Settings(
        initial_capital=10000.0,
        simulation_end_ist=sim_end,
        database_url=f"sqlite:///{db_file.as_posix()}",
        watchlist=("ITC.NS",),
    )
    db = Database(settings)

    current_time = [datetime(2026, 12, 14, 14, 0, tzinfo=IST)]
    intra = _make_trending_df(bars=70, start_price=480.0, step=0.08, last_vol_mult=1.8)
    daily = _make_trending_df(bars=40, start_price=430.0, step=0.6, last_vol_mult=1.2)
    entry_price = round(float(intra["Close"].iloc[-1]), 2)

    market_payload = {
        "ITC.NS": SymbolMarketData(
            symbol="ITC.NS",
            price=entry_price,
            prev_close=entry_price - 5.0,
            change_pct=1.0,
            intraday_df=intra,
            daily_df=daily,
            fetched_at=current_time[0],
        )
    }

    engine = TradingEngine(
        db=db,
        settings=settings,
        fetcher=lambda _: market_payload,
        clock=lambda: current_time[0],
    )

    tick1 = engine.run_tick()
    assert tick1["status"] == "ok"
    assert tick1["trades_executed"] == 1

    state1 = engine.get_dashboard_state()
    assert len(state1["positions"]) == 1
    target_price = state1["positions"][0]["take_profit"]

    # Price rallies past take-profit
    intra_rally = intra.copy()
    intra_rally.iloc[-1, intra_rally.columns.get_loc("Close")] = target_price + 2.0
    market_payload["ITC.NS"] = SymbolMarketData(
        symbol="ITC.NS",
        price=round(target_price + 2.0, 2),
        prev_close=entry_price,
        change_pct=4.5,
        intraday_df=intra_rally,
        daily_df=daily,
        fetched_at=current_time[0],
    )
    tick2 = engine.run_tick()
    assert tick2["trades_executed"] == 1

    state2 = engine.get_dashboard_state()
    assert len(state2["positions"]) == 0
    assert state2["portfolio"]["total_trades"] == 1
    assert state2["portfolio"]["winning_trades"] == 1
    assert state2["portfolio"]["total_equity"] > 10000.0

    # Fast-forward past Sunday 2:00 PM IST deadline
    current_time[0] = datetime(2026, 12, 20, 14, 1, tzinfo=IST)
    tick3 = engine.run_tick()
    assert tick3["status"] == "simulation_ended"
    assert engine.get_dashboard_state()["meta"]["simulation_ended"] is True


def test_fastapi_endpoints(tmp_path: Path):
    db_file = tmp_path / "api_test.db"
    settings = Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        watchlist=("ITC.NS",),
    )
    db = Database(settings)
    intra = _make_trending_df()
    daily = _make_trending_df(bars=40, start_price=430.0, step=2.1)
    now = datetime(2026, 12, 14, 14, 0, tzinfo=IST)
    engine = TradingEngine(
        db=db,
        settings=settings,
        fetcher=lambda _: {
            "ITC.NS": SymbolMarketData("ITC.NS", 510.0, 505.0, 0.99, intra, daily, now)
        },
        clock=lambda: now,
    )
    app = create_app(
        engine_override=engine,
        enable_background=False,
        candle_fetcher=lambda sym, interval: [
            {"time": now.isoformat(), "open": 508.0, "high": 512.0, "low": 507.0, "close": 510.0, "volume": 12000}
        ],
    )
    client = TestClient(app)

    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200
    scan_resp = client.post("/api/scan")
    assert scan_resp.status_code == 200
    body = scan_resp.json()
    assert body["state"]["portfolio"]["initial_capital"] == 10000.0
    assert len(body["state"]["watchlist"]) == 1

    candles_resp = client.get("/api/candles/ITC.NS?interval=15m")
    assert candles_resp.status_code == 200
    assert len(candles_resp.json()["candles"]) == 1
    assert client.get("/api/candles/UNKNOWN.NS").status_code == 404


def _make_bearish_df(bars: int = 70, start_price: float = 24500.0) -> pd.DataFrame:
    closes = [start_price - i * 8.0 for i in range(bars)]
    opens = [c + 3.0 for c in closes]
    highs = [o + 4.0 for o in opens]
    lows = [c - 4.0 for c in closes]
    vols = [0.0] * bars
    return pd.DataFrame({"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols})


def test_nifty_bearish_regime_and_sector_cap_and_partial_tp(tmp_path: Path):
    db_file = tmp_path / "advanced.db"
    settings = Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        watchlist=("SBIN.NS", "AXISBANK.NS"),
        max_per_sector=1,
    )
    db = Database(settings)
    now = datetime(2026, 12, 14, 14, 0, tzinfo=IST)

    intra = _make_trending_df(bars=70, start_price=480.0, step=0.08, last_vol_mult=1.8)
    daily = _make_trending_df(bars=40, start_price=430.0, step=0.6, last_vol_mult=1.2)
    price = round(float(intra["Close"].iloc[-1]), 2)

    bear_nifty = _make_bearish_df()
    payload = {
        "^NSEI": SymbolMarketData("^NSEI", float(bear_nifty["Close"].iloc[-1]), 24600.0, -1.2, bear_nifty, bear_nifty, now),
        "SBIN.NS": SymbolMarketData("SBIN.NS", price, price - 5.0, 1.0, intra, daily, now),
        "AXISBANK.NS": SymbolMarketData("AXISBANK.NS", price, price - 5.0, 1.0, intra, daily, now),
    }

    engine = TradingEngine(db=db, settings=settings, fetcher=lambda _: payload, clock=lambda: now)
    res_bear = engine.run_tick()
    assert res_bear["nifty_regime"] == "BEARISH"
    assert res_bear["trades_executed"] == 0  # blocked by bearish Nifty

    # Flip Nifty bullish -> should buy ONLY 1 Banking stock due to sector cap=1
    bull_nifty = _make_trending_df(bars=70, start_price=24000.0, step=2.0)
    payload["^NSEI"] = SymbolMarketData(
        "^NSEI", float(bull_nifty["Close"].iloc[-1]), float(bull_nifty["Close"].iloc[-1]) - 50.0, 0.4, bull_nifty, bull_nifty, now
    )
    res_bull = engine.run_tick()
    assert res_bull["nifty_regime"] == "BULLISH"
    assert res_bull["trades_executed"] == 1
    state_after_buy = engine.get_dashboard_state()
    assert len(state_after_buy["positions"]) == 1

    # Price rallies to +1.6R (before 2.2R target) -> should partial scale out 50%
    pos = state_after_buy["positions"][0]
    sym = pos["symbol"]
    orig_qty = pos["qty"]
    initial_risk = pos["entry_price"] - pos["stop_loss"]
    partial_price = round(pos["entry_price"] + 1.6 * initial_risk, 2)

    intra_up = intra.copy()
    intra_up.iloc[-1, intra_up.columns.get_loc("Close")] = partial_price
    payload[sym] = SymbolMarketData(sym, partial_price, price, 2.5, intra_up, daily, now)

    res_partial = engine.run_tick()
    assert res_partial["trades_executed"] == 1
    state_after_partial = engine.get_dashboard_state()
    assert state_after_partial["positions"][0]["qty"] == orig_qty - (orig_qty // 2)
    assert state_after_partial["portfolio"]["total_trades"] == 1

