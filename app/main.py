"""FastAPI application with continuous 24/7 background loop, keep-alive, and PWA dashboard."""

import asyncio
from contextlib import asynccontextmanager, suppress
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
import httpx

from app.config import DEFAULT_WATCHLIST, INDEX_SYMBOL, get_settings
from app.database import Database
from app.engine import TradingEngine
from app.market_data import fetch_symbol_candles

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    engine_override: TradingEngine | None = None,
    enable_background: bool = True,
    candle_fetcher=fetch_symbol_candles,
) -> FastAPI:
    settings = get_settings()
    if engine_override is not None:
        engine = engine_override
    else:
        db = Database(settings)
        engine = TradingEngine(db=db, settings=settings)

    async def trading_loop() -> None:
        # Initial scan on startup so live NSE prices & watchlist populate immediately
        try:
            result = await asyncio.to_thread(engine.run_tick, True)
            logger.info("Initial scan result: %s", result)
        except Exception as exc:
            logger.exception("Initial scan failed: %s", exc)

        while True:
            await asyncio.sleep(settings.scan_interval_seconds)
            try:
                result = await asyncio.to_thread(engine.run_tick, False)
                logger.info("Scheduled tick result: %s", result)
            except Exception as exc:
                logger.exception("Scheduled tick failed: %s", exc)

    async def keepalive_loop() -> None:
        target = settings.keepalive_url.rstrip("/")
        if not target:
            return
        async with httpx.AsyncClient(timeout=15.0) as client:
            while True:
                await asyncio.sleep(540)  # every 9 minutes (< 15m Render free sleep timeout)
                try:
                    resp = await client.get(f"{target}/health")
                    logger.info("Keep-alive ping %s/health -> %s", target, resp.status_code)
                except Exception as exc:
                    logger.warning("Keep-alive ping failed: %s", exc)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks: list[asyncio.Task] = []
        if enable_background:
            tasks.append(asyncio.create_task(trading_loop()))
            if settings.keepalive_url:
                tasks.append(asyncio.create_task(keepalive_loop()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(
        title="NSE Rs. 10,000 Paper Trader",
        version="1.1.0",
        lifespan=lifespan,
    )
    app.state.engine = engine

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/health")
    def health() -> dict:
        state = engine.get_dashboard_state()
        return {
            "ok": True,
            "market_open": state["meta"]["market_open"],
            "simulation_ended": state["meta"]["simulation_ended"],
            "total_equity": state["portfolio"]["total_equity"],
            "last_scan_at": state["portfolio"]["last_scan_at"],
            "latest_quote_at": state["meta"]["latest_quote_at"],
        }

    @app.get("/api/state")
    def api_state() -> dict:
        return engine.get_dashboard_state()

    @app.post("/api/scan")
    async def api_scan() -> dict:
        result = await asyncio.to_thread(engine.run_tick, True)
        return {"tick": result, "state": engine.get_dashboard_state()}

    @app.get("/api/candles/{symbol}")
    async def api_candles(
        symbol: str,
        interval: str = Query(default="15m", pattern="^(5m|15m|1d)$"),
    ) -> dict:
        allowed = set(DEFAULT_WATCHLIST) | set(settings.watchlist) | {INDEX_SYMBOL, settings.index_symbol}
        if symbol not in allowed:
            raise HTTPException(status_code=404, detail="Unknown symbol")

        candles = await asyncio.to_thread(candle_fetcher, symbol, interval)
        state = engine.get_dashboard_state()
        pos_match = next((p for p in state["positions"] if p["symbol"] == symbol), None)
        return {
            "symbol": symbol,
            "interval": interval,
            "candles": candles,
            "position": pos_match,
        }

    @app.get("/manifest.json")
    def manifest():
        return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")

    @app.get("/icon.svg")
    def icon():
        return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            return HTMLResponse("<h1>Dashboard loading...</h1>", status_code=200)
        return HTMLResponse(index_file.read_text(encoding="utf-8"))

    return app


app = create_app()
