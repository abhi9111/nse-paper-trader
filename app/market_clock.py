"""IST market hours and simulation window helpers for NSE."""

from datetime import datetime, time, timedelta
from app.config import IST

MARKET_OPEN_TIME = time(9, 15)
ENTRY_OPEN_TIME = time(9, 30)
ENTRY_CLOSE_TIME = time(15, 15)
MARKET_CLOSE_TIME = time(15, 30)

# Standard NSE fixed weekday holidays (MM-DD) for 2026; Dec 14-20 has no holiday.
FIXED_NSE_HOLIDAYS_2026 = {
    "2026-01-26",
    "2026-05-01",
    "2026-10-02",
    "2026-12-25",
}


def now_ist() -> datetime:
    """Return current timezone-aware IST datetime."""
    return datetime.now(IST)


def is_nse_market_open(dt: datetime | None = None) -> bool:
    """Return True if NSE cash market is currently open (Mon-Fri 09:15-15:30 IST)."""
    current = (dt or now_ist()).astimezone(IST)
    if current.weekday() >= 5:  # Saturday=5, Sunday=6
        return False
    if current.strftime("%Y-%m-%d") in FIXED_NSE_HOLIDAYS_2026:
        return False
    t = current.time()
    return MARKET_OPEN_TIME <= t <= MARKET_CLOSE_TIME


def is_entry_window_open(dt: datetime | None = None) -> bool:
    """Skip first/last 15m noise for new entries (09:30-15:15 IST)."""
    if not is_nse_market_open(dt):
        return False
    current = (dt or now_ist()).astimezone(IST)
    t = current.time()
    return ENTRY_OPEN_TIME <= t <= ENTRY_CLOSE_TIME


def is_simulation_ended(sim_end: datetime, dt: datetime | None = None) -> bool:
    """Return True once the simulation deadline (Sunday 2:00 PM IST) has passed."""
    current = (dt or now_ist()).astimezone(IST)
    return current >= sim_end.astimezone(IST)


def seconds_until_simulation_end(sim_end: datetime, dt: datetime | None = None) -> int:
    """Return remaining seconds until simulation deadline (clamped at 0)."""
    current = (dt or now_ist()).astimezone(IST)
    delta = (sim_end.astimezone(IST) - current).total_seconds()
    return max(0, int(delta))


def next_market_open_ist(dt: datetime | None = None) -> datetime:
    """Return the next NSE market open timestamp in IST."""
    current = (dt or now_ist()).astimezone(IST)
    candidate_date = current.date()
    if current.weekday() < 5 and current.time() < MARKET_OPEN_TIME:
        candidate = datetime.combine(candidate_date, MARKET_OPEN_TIME, tzinfo=IST)
        if candidate.strftime("%Y-%m-%d") not in FIXED_NSE_HOLIDAYS_2026:
            return candidate

    for offset in range(1, 8):
        next_day = candidate_date + timedelta(days=offset)
        if next_day.weekday() < 5 and next_day.strftime("%Y-%m-%d") not in FIXED_NSE_HOLIDAYS_2026:
            return datetime.combine(next_day, MARKET_OPEN_TIME, tzinfo=IST)

    return datetime.combine(candidate_date + timedelta(days=1), MARKET_OPEN_TIME, tzinfo=IST)
