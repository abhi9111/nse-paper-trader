# NSE Rs. 10,000 Paper Trading Bot

Autonomous simulated NSE equity momentum trader built with **FastAPI**, **SQLAlchemy**, and **yfinance**, configured to run continuously until **Sunday, Dec 20, 2026 at 2:00 PM IST** (`2026-12-20T14:00:00+05:30`).

## Features
- **Initial Capital:** ₹10,000 virtual cash with realistic NSE equity delivery charges (STT, exchange fee, SEBI fee, stamp duty, GST).
- **Strategy:** Balanced Swing/Intraday Momentum across 24 liquid NSE large/mid-cap stocks using Daily EMA(20), 15m EMA(20)/EMA(50), RSI(14), MACD histogram, volume ratio, and ATR-calibrated Stop-Loss & Take-Profit (`1:2.2` R:R).
- **Risk Controls:**
  - Max 3 concurrent open positions (max 40% equity per slot)
  - Max 2% account risk per trade
  - Automatic breakeven + trailing stop-loss ratchet (`+1R` / `+1.5R`)
  - Daily loss limit (`-4%`) and max drawdown guard (`-15%`)
  - Market-hours gate (NSE Mon–Fri `09:15–15:30 IST`) + automatic simulation cutoff at Sunday 2:00 PM IST
- **Live Web Dashboard:** Equity curve, open positions, trade history with decision notes, and live watchlist scanner.
- **Database Persistence:** Uses PostgreSQL automatically when `DATABASE_URL` is set (Render Postgres) and falls back to local SQLite (`data/trader.db`).

## Local Setup

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000`.

## Deploying on Render (Free Tier Tip)

1. Push this repository to GitHub.
2. On Render, click **New + -> Blueprint** and select the repo (`render.yaml` provisions both the web service and a free PostgreSQL database so trade state persists across restarts).
3. **Keep-Alive Note:** Render's free Web Service sleeps after 15 minutes with no incoming HTTP traffic. To keep the background scanner ticking during NSE market hours (Mon–Fri `09:15–15:30 IST`), set up a free ping every 5–10 minutes (e.g. UptimeRobot or cron-job.org) pointing to `https://<your-app>.onrender.com/health`.
