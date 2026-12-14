"""Configuration settings for the NSE Paper Trading Simulator."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import os

IST = timezone(timedelta(hours=5, minutes=30), name="IST")

INDEX_SYMBOL = "^NSEI"

SECTOR_MAP: dict[str, str] = {
    "RELIANCE.NS": "Energy",
    "ONGC.NS": "Energy",
    "BPCL.NS": "Energy",
    "INFY.NS": "IT",
    "WIPRO.NS": "IT",
    "HCLTECH.NS": "IT",
    "TECHM.NS": "IT",
    "HDFCBANK.NS": "Banking",
    "ICICIBANK.NS": "Banking",
    "SBIN.NS": "Banking",
    "AXISBANK.NS": "Banking",
    "BANKBARODA.NS": "Banking",
    "SUNPHARMA.NS": "Pharma",
    "CIPLA.NS": "Pharma",
    "ITC.NS": "FMCG",
    "BHARTIARTL.NS": "Telecom",
    "ADANIPORTS.NS": "Infra",
    "NTPC.NS": "Power",
    "POWERGRID.NS": "Power",
    "COALINDIA.NS": "Metals",
    "TATASTEEL.NS": "Metals",
    "HINDALCO.NS": "Metals",
    "JSWSTEEL.NS": "Metals",
    "BEL.NS": "Defence",
}

DEFAULT_WATCHLIST: tuple[str, ...] = tuple(SECTOR_MAP.keys())


def normalize_database_url(raw_url: str | None) -> str:
    """Normalize Render/Heroku postgres URLs for SQLAlchemy + psycopg v3."""
    if not raw_url:
        os.makedirs("data", exist_ok=True)
        return "sqlite:///data/trader.db"
    if raw_url.startswith("postgres://"):
        return raw_url.replace("postgres://", "postgresql+psycopg://", 1)
    if raw_url.startswith("postgresql://") and "+psycopg" not in raw_url:
        return raw_url.replace("postgresql://", "postgresql+psycopg://", 1)
    return raw_url


def parse_ist_datetime(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp and ensure IST timezone."""
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


@dataclass(frozen=True)
class Settings:
    initial_capital: float = float(os.getenv("INITIAL_CAPITAL", "10000"))
    simulation_end_ist: datetime = field(
        default_factory=lambda: parse_ist_datetime(
            os.getenv("SIMULATION_END_IST", "2026-12-20T14:00:00+05:30")
        )
    )
    scan_interval_seconds: int = int(os.getenv("SCAN_INTERVAL_SECONDS", "60"))
    max_positions: int = int(os.getenv("MAX_POSITIONS", "3"))
    risk_per_trade_pct: float = float(os.getenv("RISK_PER_TRADE_PCT", "0.02"))
    max_allocation_pct: float = float(os.getenv("MAX_ALLOCATION_PCT", "0.40"))
    daily_loss_limit_pct: float = float(os.getenv("DAILY_LOSS_LIMIT_PCT", "0.04"))
    max_drawdown_pct: float = float(os.getenv("MAX_DRAWDOWN_PCT", "0.15"))
    index_symbol: str = os.getenv("INDEX_SYMBOL", INDEX_SYMBOL)
    max_per_sector: int = int(os.getenv("MAX_PER_SECTOR", "1"))
    keepalive_url: str = field(
        default_factory=lambda: (
            os.getenv("KEEPALIVE_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
        ).strip()
    )
    database_url: str = field(
        default_factory=lambda: normalize_database_url(os.getenv("DATABASE_URL"))
    )
    watchlist: tuple[str, ...] = DEFAULT_WATCHLIST


def get_settings() -> Settings:
    """Return current runtime settings."""
    return Settings()
