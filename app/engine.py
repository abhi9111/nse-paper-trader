"""Core paper-trading simulation engine with Nifty regime, sector cap, and partial TP."""

from collections import Counter
from datetime import datetime, timedelta
import json
import logging
from typing import Callable

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.charges import calculate_equity_charges
from app.config import IST, SECTOR_MAP, Settings, get_settings
from app.database import Database
from app.market_clock import (
    is_entry_window_open,
    is_nse_market_open,
    is_simulation_ended,
    next_market_open_ist,
    now_ist,
    seconds_until_simulation_end,
)
from app.market_data import SymbolMarketData, fetch_watchlist_data
from app.models import EquitySnapshot, PortfolioState, Position, ScanCache, TradeLog
from app.strategy import (
    IndexRegime,
    SignalAnalysis,
    compute_position_size,
    compute_trailing_stop,
    evaluate_index_regime,
    evaluate_symbol,
)

logger = logging.getLogger(__name__)

MarketFetcher = Callable[[tuple[str, ...]], dict[str, SymbolMarketData]]
ClockFn = Callable[[], datetime]


def _to_ist_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST).isoformat()
    return dt.astimezone(IST).isoformat()


class TradingEngine:
    """Orchestrates market scans, regime filtering, sizing, partial exits, and trailing stops."""

    def __init__(
        self,
        db: Database,
        settings: Settings | None = None,
        fetcher: MarketFetcher = fetch_watchlist_data,
        clock: ClockFn = now_ist,
    ):
        self.db = db
        self.settings = settings or get_settings()
        self.fetcher = fetcher
        self.clock = clock
        self.last_regime: IndexRegime | None = None
        self._ensure_initialized()

    def _ensure_initialized(self) -> None:
        now = self.clock()
        with self.db.session() as session:
            portfolio = session.get(PortfolioState, 1)
            if portfolio is None:
                portfolio = PortfolioState(
                    id=1,
                    initial_capital=self.settings.initial_capital,
                    cash=self.settings.initial_capital,
                    realized_pnl=0.0,
                    total_charges=0.0,
                    total_trades=0,
                    winning_trades=0,
                    daily_start_equity=self.settings.initial_capital,
                    daily_date=now.strftime("%Y-%m-%d"),
                    halted_reason=None,
                    last_scan_at=None,
                    simulation_started_at=now,
                    simulation_ended=is_simulation_ended(self.settings.simulation_end_ist, now),
                )
                session.add(portfolio)
                session.add(
                    EquitySnapshot(
                        timestamp=now,
                        equity=self.settings.initial_capital,
                        cash=self.settings.initial_capital,
                        unrealized_pnl=0.0,
                    )
                )

    def _compute_unrealized_pnl(self, positions: list[Position]) -> tuple[float, float]:
        market_value = sum(p.qty * p.current_price for p in positions)
        unrealized = sum((p.current_price - p.entry_price) * p.qty for p in positions)
        return round(market_value, 2), round(unrealized, 2)

    def _roll_daily_limits(self, portfolio: PortfolioState, total_equity: float, now: datetime) -> None:
        today_str = now.strftime("%Y-%m-%d")
        if portfolio.daily_date != today_str:
            portfolio.daily_date = today_str
            portfolio.daily_start_equity = round(total_equity, 2)
            if portfolio.halted_reason and portfolio.halted_reason.startswith("Daily loss"):
                portfolio.halted_reason = None

        max_dd_floor = portfolio.initial_capital * (1.0 - self.settings.max_drawdown_pct)
        daily_floor = portfolio.daily_start_equity * (1.0 - self.settings.daily_loss_limit_pct)

        if total_equity <= max_dd_floor:
            portfolio.halted_reason = (
                f"Max drawdown limit (-{self.settings.max_drawdown_pct * 100:.0f}%) reached"
            )
        elif total_equity <= daily_floor:
            portfolio.halted_reason = (
                f"Daily loss limit (-{self.settings.daily_loss_limit_pct * 100:.0f}%) reached"
            )

    def _record_equity_snapshot(
        self,
        session: Session,
        now: datetime,
        equity: float,
        cash: float,
        unrealized: float,
        force: bool = False,
    ) -> None:
        latest = session.execute(
            select(EquitySnapshot).order_by(EquitySnapshot.id.desc()).limit(1)
        ).scalar_one_or_none()
        if not force and latest is not None:
            latest_ts = latest.timestamp
            if latest_ts.tzinfo is None:
                latest_ts = latest_ts.replace(tzinfo=now.tzinfo)
            if (now - latest_ts) < timedelta(minutes=5):
                return
        session.add(
            EquitySnapshot(
                timestamp=now,
                equity=round(equity, 2),
                cash=round(cash, 2),
                unrealized_pnl=round(unrealized, 2),
            )
        )

    def _partial_close_position(
        self,
        session: Session,
        portfolio: PortfolioState,
        pos: Position,
        exit_price: float,
        now: datetime,
    ) -> bool:
        """Sell 50% of shares at +1.5R if not already scaled out."""
        if pos.qty < 2:
            return False
        already_trimmed = session.execute(
            select(TradeLog.id).where(
                TradeLog.symbol == pos.symbol,
                TradeLog.side == "SELL",
                TradeLog.executed_at >= pos.opened_at,
            )
        ).first()
        if already_trimmed is not None:
            return False

        trim_qty = pos.qty // 2
        if trim_qty <= 0:
            return False

        entry_charge_share = round(pos.entry_charges * (trim_qty / pos.qty), 2)
        gross_value = round(trim_qty * exit_price, 2)
        charges = calculate_equity_charges("SELL", gross_value).total
        net_proceeds = round(gross_value - charges, 2)
        realized_pnl = round(net_proceeds - (trim_qty * pos.entry_price + entry_charge_share), 2)

        pos.qty -= trim_qty
        pos.entry_charges = round(max(0.0, pos.entry_charges - entry_charge_share), 2)
        pos.stop_loss = max(pos.stop_loss, round(pos.entry_price * 1.003, 2))

        portfolio.cash = round(portfolio.cash + net_proceeds, 2)
        portfolio.realized_pnl = round(portfolio.realized_pnl + realized_pnl, 2)
        portfolio.total_charges = round(portfolio.total_charges + charges, 2)
        portfolio.total_trades += 1
        if realized_pnl > 0:
            portfolio.winning_trades += 1

        session.add(
            TradeLog(
                symbol=pos.symbol,
                side="SELL",
                qty=trim_qty,
                price=round(exit_price, 2),
                turnover=gross_value,
                charges=charges,
                realized_pnl=realized_pnl,
                reason=f"Partial Profit +1.5R scaled out {trim_qty} sh @ {exit_price:.2f}",
                executed_at=now,
            )
        )
        logger.info("PARTIAL SELL %s x%d @ %.2f | PnL: %.2f", pos.symbol, trim_qty, exit_price, realized_pnl)
        return True

    def _close_position(
        self,
        session: Session,
        portfolio: PortfolioState,
        pos: Position,
        exit_price: float,
        reason: str,
        now: datetime,
    ) -> None:
        gross_value = round(pos.qty * exit_price, 2)
        charges = calculate_equity_charges("SELL", gross_value).total
        net_proceeds = round(gross_value - charges, 2)
        cost_basis = pos.qty * pos.entry_price + pos.entry_charges
        realized_pnl = round(net_proceeds - cost_basis, 2)

        portfolio.cash = round(portfolio.cash + net_proceeds, 2)
        portfolio.realized_pnl = round(portfolio.realized_pnl + realized_pnl, 2)
        portfolio.total_charges = round(portfolio.total_charges + charges, 2)
        portfolio.total_trades += 1
        if realized_pnl > 0:
            portfolio.winning_trades += 1

        session.add(
            TradeLog(
                symbol=pos.symbol,
                side="SELL",
                qty=pos.qty,
                price=round(exit_price, 2),
                turnover=gross_value,
                charges=charges,
                realized_pnl=realized_pnl,
                reason=reason,
                executed_at=now,
            )
        )
        session.delete(pos)
        logger.info("SELL %s x%d @ %.2f | PnL: %.2f | %s", pos.symbol, pos.qty, exit_price, realized_pnl, reason)

    def _open_position(
        self,
        session: Session,
        portfolio: PortfolioState,
        sig: SignalAnalysis,
        qty: int,
        now: datetime,
    ) -> None:
        turnover = round(qty * sig.price, 2)
        charges = calculate_equity_charges("BUY", turnover).total
        total_outlay = round(turnover + charges, 2)
        if total_outlay > portfolio.cash:
            return

        portfolio.cash = round(portfolio.cash - total_outlay, 2)
        portfolio.total_charges = round(portfolio.total_charges + charges, 2)
        sector = SECTOR_MAP.get(sig.symbol, "Equity")
        reason_text = f"[{sector}] Score {sig.score}/100 | " + ", ".join(sig.reasons[:4])

        session.add(
            Position(
                symbol=sig.symbol,
                qty=qty,
                entry_price=sig.price,
                current_price=sig.price,
                highest_price=sig.price,
                initial_stop=sig.suggested_stop,
                stop_loss=sig.suggested_stop,
                take_profit=sig.suggested_target,
                entry_charges=charges,
                entry_reason=reason_text,
                opened_at=now,
            )
        )
        session.add(
            TradeLog(
                symbol=sig.symbol,
                side="BUY",
                qty=qty,
                price=sig.price,
                turnover=turnover,
                charges=charges,
                realized_pnl=None,
                reason=reason_text,
                executed_at=now,
            )
        )
        logger.info("BUY %s x%d @ %.2f | SL %.2f | TP %.2f", sig.symbol, qty, sig.price, sig.suggested_stop, sig.suggested_target)

    def run_tick(self, force_scan: bool = False, ignore_market_hours: bool = False) -> dict:
        """Fetch quotes, assess Nifty regime, refresh signals, and execute rules."""
        now = self.clock()
        sim_ended = is_simulation_ended(self.settings.simulation_end_ist, now)
        market_open = is_nse_market_open(now) or ignore_market_hours
        entry_window_open = is_entry_window_open(now) or ignore_market_hours

        if sim_ended:
            with self.db.session() as session:
                portfolio = session.get(PortfolioState, 1)
                assert portfolio is not None
                portfolio.simulation_ended = True
                portfolio.halted_reason = "Simulation window ended (Sunday 2:00 PM IST)"
            return {"status": "simulation_ended", "market_open": market_open, "trades_executed": 0}

        if not market_open and not force_scan:
            return {"status": "market_closed", "market_open": False, "trades_executed": 0}

        fetch_symbols = (*self.settings.watchlist, self.settings.index_symbol)
        market_data = self.fetcher(fetch_symbols)
        if not market_data:
            return {"status": "no_market_data", "market_open": market_open, "trades_executed": 0}

        index_data = market_data.get(self.settings.index_symbol)
        index_change_pct: float | None = None
        if index_data is not None:
            self.last_regime = evaluate_index_regime(
                price=index_data.price,
                change_pct=index_data.change_pct,
                intraday_df=index_data.intraday_df,
            )
            index_change_pct = index_data.change_pct

        analyses: dict[str, SignalAnalysis] = {}
        for symbol in self.settings.watchlist:
            data = market_data.get(symbol)
            if data is None:
                continue
            analyses[symbol] = evaluate_symbol(
                symbol=symbol,
                price=data.price,
                change_pct=data.change_pct,
                intraday_df=data.intraday_df,
                daily_df=data.daily_df,
                index_change_pct=index_change_pct,
            )

        trades_executed = 0

        with self.db.session() as session:
            portfolio = session.get(PortfolioState, 1)
            assert portfolio is not None
            portfolio.last_scan_at = now

            session.execute(delete(ScanCache))
            for sig in sorted(analyses.values(), key=lambda s: s.score, reverse=True):
                quote_ts = market_data[sig.symbol].quote_time or now
                session.add(
                    ScanCache(
                        symbol=sig.symbol,
                        price=sig.price,
                        change_pct=sig.change_pct,
                        score=sig.score,
                        action=sig.action,
                        rsi_14=sig.rsi_14,
                        volume_ratio=sig.volume_ratio,
                        suggested_stop=sig.suggested_stop,
                        suggested_target=sig.suggested_target,
                        reasons_json=json.dumps(sig.reasons),
                        updated_at=quote_ts,
                    )
                )

            positions = list(session.execute(select(Position)).scalars().all())
            for pos in positions:
                if pos.symbol in market_data:
                    live_price = market_data[pos.symbol].price
                    pos.current_price = live_price
                    pos.highest_price = max(pos.highest_price, live_price)
                    pos.stop_loss = compute_trailing_stop(
                        entry_price=pos.entry_price,
                        initial_stop=pos.initial_stop,
                        current_stop=pos.stop_loss,
                        highest_price=pos.highest_price,
                    )

            market_value, unrealized = self._compute_unrealized_pnl(positions)
            total_equity = round(portfolio.cash + market_value, 2)
            self._roll_daily_limits(portfolio, total_equity, now)

            if market_open:
                # 1. Evaluate exits & +1.5R partial scaling on open positions
                for pos in list(positions):
                    sig = analyses.get(pos.symbol)
                    if sig is None:
                        continue
                    live_price = sig.price
                    exit_reason = None
                    if live_price <= pos.stop_loss:
                        exit_reason = (
                            f"Trailing Stop hit @ {live_price:.2f} (SL {pos.stop_loss:.2f})"
                            if pos.stop_loss >= pos.entry_price
                            else f"Stop-Loss hit @ {live_price:.2f} (SL {pos.stop_loss:.2f})"
                        )
                    elif live_price >= pos.take_profit:
                        exit_reason = f"Take-Profit target hit @ {live_price:.2f} (TP {pos.take_profit:.2f})"
                    elif sig.action == "AVOID" and sig.rsi_14 < 38.0:
                        exit_reason = f"Momentum breakdown (RSI {sig.rsi_14:.1f}) @ {live_price:.2f}"

                    if exit_reason:
                        self._close_position(session, portfolio, pos, live_price, exit_reason, now)
                        positions.remove(pos)
                        trades_executed += 1
                    else:
                        initial_risk = pos.entry_price - pos.initial_stop
                        if initial_risk > 0 and (live_price - pos.entry_price) >= 1.5 * initial_risk:
                            if self._partial_close_position(session, portfolio, pos, live_price, now):
                                trades_executed += 1

                market_value, unrealized = self._compute_unrealized_pnl(positions)
                total_equity = round(portfolio.cash + market_value, 2)

                # 2. Evaluate new BUY entries gated by Nifty regime, time window & sector cap
                regime_allows_buys = self.last_regime is None or self.last_regime.bullish
                open_count = len(positions)
                if (
                    portfolio.halted_reason is None
                    and entry_window_open
                    and regime_allows_buys
                    and open_count < self.settings.max_positions
                ):
                    held_symbols = {p.symbol for p in positions}
                    sector_counts = Counter(SECTOR_MAP.get(p.symbol, "Equity") for p in positions)
                    candidates = [
                        sig
                        for sig in analyses.values()
                        if sig.action == "BUY" and sig.symbol not in held_symbols
                    ]
                    candidates.sort(key=lambda s: (s.score, s.rel_strength, s.volume_ratio), reverse=True)

                    for sig in candidates:
                        if open_count >= self.settings.max_positions:
                            break
                        sector = SECTOR_MAP.get(sig.symbol, "Equity")
                        if sector_counts[sector] >= self.settings.max_per_sector:
                            continue
                        qty = compute_position_size(
                            available_cash=portfolio.cash,
                            total_equity=total_equity,
                            entry_price=sig.price,
                            stop_price=sig.suggested_stop,
                            risk_per_trade_pct=self.settings.risk_per_trade_pct,
                            max_allocation_pct=self.settings.max_allocation_pct,
                        )
                        if qty <= 0:
                            continue
                        est_charges = calculate_equity_charges("BUY", qty * sig.price).total
                        if qty * sig.price + est_charges > portfolio.cash:
                            continue
                        self._open_position(session, portfolio, sig, qty, now)
                        held_symbols.add(sig.symbol)
                        sector_counts[sector] += 1
                        open_count += 1
                        trades_executed += 1

                session.flush()
                positions = list(session.execute(select(Position)).scalars().all())
                market_value, unrealized = self._compute_unrealized_pnl(positions)
                total_equity = round(portfolio.cash + market_value, 2)

            self._record_equity_snapshot(
                session,
                now=now,
                equity=total_equity,
                cash=portfolio.cash,
                unrealized=unrealized,
                force=trades_executed > 0,
            )

        return {
            "status": "ok",
            "market_open": market_open,
            "entry_window_open": entry_window_open,
            "nifty_regime": self.last_regime.label if self.last_regime else "UNKNOWN",
            "symbols_scanned": len(analyses),
            "trades_executed": trades_executed,
            "scanned_at": now.isoformat(),
        }

    def get_dashboard_state(self) -> dict:
        """Return full serialized portfolio, positions, trades, equity curve, and watchlist."""
        now = self.clock()
        sim_ended = is_simulation_ended(self.settings.simulation_end_ist, now)
        market_open = is_nse_market_open(now)

        with self.db.session() as session:
            portfolio = session.get(PortfolioState, 1)
            assert portfolio is not None
            positions = list(session.execute(select(Position).order_by(Position.opened_at.desc())).scalars().all())
            trades = list(
                session.execute(select(TradeLog).order_by(TradeLog.executed_at.desc()).limit(100))
                .scalars()
                .all()
            )
            snapshots = list(
                session.execute(select(EquitySnapshot).order_by(EquitySnapshot.id.asc())).scalars().all()
            )
            scans = list(
                session.execute(select(ScanCache).order_by(ScanCache.score.desc())).scalars().all()
            )

            market_value, unrealized = self._compute_unrealized_pnl(positions)
            total_equity = round(portfolio.cash + market_value, 2)
            net_pnl = round(total_equity - portfolio.initial_capital, 2)
            net_return_pct = round((net_pnl / portfolio.initial_capital) * 100.0, 2)
            win_rate = (
                round((portfolio.winning_trades / portfolio.total_trades) * 100.0, 1)
                if portfolio.total_trades > 0
                else 0.0
            )

            return {
                "meta": {
                    "now_ist": now.isoformat(),
                    "simulation_end_ist": self.settings.simulation_end_ist.isoformat(),
                    "seconds_remaining": seconds_until_simulation_end(self.settings.simulation_end_ist, now),
                    "simulation_ended": sim_ended or portfolio.simulation_ended,
                    "market_open": market_open,
                    "entry_window_open": is_entry_window_open(now),
                    "next_market_open_ist": next_market_open_ist(now).isoformat(),
                    "scan_interval_seconds": self.settings.scan_interval_seconds,
                    "data_feed": "Yahoo Finance Live NSE (1m LTP + Nifty Regime + VWAP)",
                    "latest_quote_at": _to_ist_iso(max((w.updated_at for w in scans), default=None)),
                    "nifty_regime": (
                        {
                            "label": self.last_regime.label,
                            "bullish": self.last_regime.bullish,
                            "price": self.last_regime.price,
                            "change_pct": self.last_regime.change_pct,
                            "reason": self.last_regime.reason,
                        }
                        if self.last_regime
                        else None
                    ),
                },
                "portfolio": {
                    "initial_capital": round(portfolio.initial_capital, 2),
                    "cash": round(portfolio.cash, 2),
                    "invested_value": market_value,
                    "total_equity": total_equity,
                    "unrealized_pnl": unrealized,
                    "realized_pnl": round(portfolio.realized_pnl, 2),
                    "net_pnl": net_pnl,
                    "net_return_pct": net_return_pct,
                    "total_charges": round(portfolio.total_charges, 2),
                    "total_trades": portfolio.total_trades,
                    "winning_trades": portfolio.winning_trades,
                    "win_rate_pct": win_rate,
                    "halted_reason": portfolio.halted_reason,
                    "last_scan_at": _to_ist_iso(portfolio.last_scan_at),
                    "max_positions": self.settings.max_positions,
                },
                "positions": [
                    {
                        "symbol": p.symbol,
                        "sector": SECTOR_MAP.get(p.symbol, "Equity"),
                        "qty": p.qty,
                        "entry_price": round(p.entry_price, 2),
                        "current_price": round(p.current_price, 2),
                        "highest_price": round(p.highest_price, 2),
                        "stop_loss": round(p.stop_loss, 2),
                        "take_profit": round(p.take_profit, 2),
                        "market_value": round(p.qty * p.current_price, 2),
                        "unrealized_pnl": round((p.current_price - p.entry_price) * p.qty, 2),
                        "unrealized_pct": round(((p.current_price - p.entry_price) / p.entry_price) * 100.0, 2),
                        "entry_reason": p.entry_reason,
                        "opened_at": _to_ist_iso(p.opened_at),
                    }
                    for p in positions
                ],
                "trades": [
                    {
                        "id": t.id,
                        "symbol": t.symbol,
                        "side": t.side,
                        "qty": t.qty,
                        "price": round(t.price, 2),
                        "turnover": round(t.turnover, 2),
                        "charges": round(t.charges, 2),
                        "realized_pnl": round(t.realized_pnl, 2) if t.realized_pnl is not None else None,
                        "reason": t.reason,
                        "executed_at": _to_ist_iso(t.executed_at),
                    }
                    for t in trades
                ],
                "equity_curve": [
                    {
                        "timestamp": _to_ist_iso(s.timestamp),
                        "equity": round(s.equity, 2),
                        "cash": round(s.cash, 2),
                        "unrealized_pnl": round(s.unrealized_pnl, 2),
                    }
                    for s in snapshots
                ],
                "watchlist": [
                    {
                        "symbol": w.symbol,
                        "sector": SECTOR_MAP.get(w.symbol, "Equity"),
                        "price": round(w.price, 2),
                        "change_pct": round(w.change_pct, 2),
                        "score": w.score,
                        "action": w.action,
                        "rsi_14": round(w.rsi_14, 1),
                        "volume_ratio": round(w.volume_ratio, 2),
                        "suggested_stop": round(w.suggested_stop, 2),
                        "suggested_target": round(w.suggested_target, 2),
                        "reasons": json.loads(w.reasons_json),
                        "updated_at": _to_ist_iso(w.updated_at),
                    }
                    for w in scans
                ],
            }
