"""
Portfolio manager — tracks open positions, realised P&L, and snapshots.
Persists state to JSON (fast reads) and SQLite (long-term history).
"""

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from config import Config
from db.models import Trade, PnLSnapshot, get_session

logger = logging.getLogger("garypto.portfolio")


@dataclass
class Position:
    symbol: str
    quantity: float
    entry_price: float
    stop_loss: float
    take_profit: float           # TP2 — final target for remaining 40 %
    entry_time: datetime
    score: int = 0
    cost_usdt: float = 0.0      # USDT spent including fees
    max_price: float = 0.0      # running high — used by trailing stop
    tp1: float = 0.0            # TP1 — first 60 % partial-exit target
    partially_closed: bool = False  # True after 60 % is taken at TP1
    stop_order_id: Optional[str] = None  # client order ID of resting exchange stop
    market: str = "spot"                 # "spot" | "futures"

    def unrealised_pnl(self, current_price: float) -> float:
        return (current_price - self.entry_price) * self.quantity

    def unrealised_pnl_pct(self, current_price: float) -> float:
        return ((current_price - self.entry_price) / self.entry_price) * 100

    def age_hours(self) -> float:
        return (datetime.now(timezone.utc) - self.entry_time).total_seconds() / 3600

    def to_dict(self, current_price: float = 0.0) -> dict:
        price = current_price or self.entry_price
        return {
            "symbol":            self.symbol,
            "quantity":          self.quantity,
            "entry_price":       round(self.entry_price, 8),
            "current_price":     round(price, 8),
            "stop_loss":         round(self.stop_loss, 8),
            "take_profit":       round(self.take_profit, 8),
            "tp1":               round(self.tp1, 8),
            "partially_closed":  self.partially_closed,
            "entry_time":        self.entry_time.isoformat(),
            "age_hours":         round(self.age_hours(), 2),
            "unrealised_pnl":    round(self.unrealised_pnl(price), 4),
            "unrealised_pnl_pct":round(self.unrealised_pnl_pct(price), 4),
            "score":             self.score,
            "cost_usdt":         round(self.cost_usdt, 4),
        }


class Portfolio:
    """
    Tracks capital, open positions, and closed trades.
    Thread-safe for read access; writes should happen from the engine thread only.
    """

    SNAPSHOT_EVERY_CYCLES = 10  # Save a P&L snapshot every N engine cycles

    def __init__(self, initial_capital: float, mode: str):
        self.mode = mode
        self.start_capital = initial_capital
        self.capital = initial_capital          # Free USDT (not in positions)
        self.peak_capital = initial_capital
        self.positions: dict[str, Position] = {}
        self.closed_trades: list[dict] = []
        self._cycle_count = 0
        self._state_file = Path(f"data/portfolio_{mode}.json")
        self.session_start: datetime = datetime.utcnow()
        self._load_state()

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def open_position(
        self,
        symbol: str,
        quantity: float,
        entry_price: float,
        stop_loss: float,
        take_profit: float,
        cost_usdt: float,
        score: int = 0,
        tp1: float = 0.0,
        stop_order_id: Optional[str] = None,
        market: str = "spot",
    ):
        self.positions[symbol] = Position(
            symbol=symbol,
            quantity=quantity,
            entry_price=entry_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            entry_time=datetime.now(timezone.utc),
            score=score,
            cost_usdt=cost_usdt,
            tp1=tp1,
            stop_order_id=stop_order_id,
            market=market,
        )
        self.capital -= cost_usdt
        self._save_state()
        logger.info(
            f"[OPEN] {symbol}  qty={quantity:.6f}  entry={entry_price:.4f}  "
            f"SL={stop_loss:.4f}  TP={take_profit:.4f}  capital_left=${self.capital:.2f}"
        )

    def close_position(
        self,
        symbol: str,
        exit_price: float,
        exit_reason: str,
        fee_usdt: float = 0.0,
    ) -> Optional[dict]:
        pos = self.positions.pop(symbol, None)
        if pos is None:
            logger.warning(f"close_position called for unknown symbol {symbol}")
            return None

        gross_pnl = (exit_price - pos.entry_price) * pos.quantity
        net_pnl   = gross_pnl - fee_usdt
        pnl_pct   = (net_pnl / pos.cost_usdt) * 100 if pos.cost_usdt > 0 else 0.0
        proceeds  = pos.quantity * exit_price - fee_usdt
        self.capital += proceeds

        if self.capital > self.peak_capital:
            self.peak_capital = self.capital

        trade = {
            "symbol": symbol,
            "side": "BUY",
            "entry_price": round(pos.entry_price, 8),
            "exit_price": round(exit_price, 8),
            "quantity": pos.quantity,
            "entry_time": pos.entry_time.isoformat(),
            "exit_time": datetime.now(timezone.utc).isoformat(),
            "pnl_usdt": round(net_pnl, 4),
            "pnl_pct": round(pnl_pct, 4),
            "exit_reason": exit_reason,
            "mode": self.mode,
        }
        self.closed_trades.append(trade)
        self._persist_trade(trade)
        self._save_state()

        emoji = "✅" if net_pnl >= 0 else "❌"
        logger.info(
            f"{emoji} [CLOSE] {symbol}  exit={exit_price:.4f}  "
            f"pnl={net_pnl:+.4f} USDT ({pnl_pct:+.2f}%)  reason={exit_reason}  "
            f"capital=${self.capital:.2f}"
        )
        return trade

    def partial_close_position(
        self,
        symbol: str,
        exit_price: float,
        qty_to_close: float,
        fee_usdt: float = 0.0,
    ) -> Optional[dict]:
        """
        Exit qty_to_close of the position at TP1.
        Moves SL to breakeven and marks the position as partially closed.
        """
        pos = self.positions.get(symbol)
        if pos is None:
            logger.warning(f"partial_close called for unknown symbol {symbol}")
            return None

        cost_per_unit = pos.cost_usdt / pos.quantity if pos.quantity > 0 else exit_price

        gross_pnl = (exit_price - pos.entry_price) * qty_to_close
        net_pnl   = gross_pnl - fee_usdt
        pnl_pct   = (net_pnl / (cost_per_unit * qty_to_close)) * 100
        proceeds  = qty_to_close * exit_price - fee_usdt

        self.capital += proceeds
        if self.capital > self.peak_capital:
            self.peak_capital = self.capital

        # Reduce remaining position; move SL to entry (breakeven)
        pos.quantity     -= qty_to_close
        pos.cost_usdt     = pos.quantity * cost_per_unit
        pos.partially_closed = True
        pos.stop_loss     = pos.entry_price   # guaranteed no loss on remainder

        self._save_state()

        result = {
            "symbol":        symbol,
            "type":          "PARTIAL_TP1",
            "exit_price":    round(exit_price, 8),
            "qty_closed":    round(qty_to_close, 8),
            "pnl_usdt":      round(net_pnl, 4),
            "pnl_pct":       round(pnl_pct, 4),
            "remaining_qty": round(pos.quantity, 8),
            "new_sl":        round(pos.stop_loss, 8),
            "tp2":           round(pos.take_profit, 8),
        }
        logger.info(
            f"[PARTIAL TP1] {symbol}  "
            f"closed={qty_to_close:.6f}  exit={exit_price:.4f}  "
            f"pnl={net_pnl:+.4f} USDT ({pnl_pct:+.2f}%)  "
            f"remaining={pos.quantity:.6f}  SL→breakeven"
        )
        return result

    # ── Stats ─────────────────────────────────────────────────────────────────

    def get_stats(self, prices: dict = None) -> dict:
        prices = prices or {}

        total_value = self.capital
        unrealised = 0.0
        for sym, pos in self.positions.items():
            price = prices.get(sym, pos.entry_price)
            unrealised += pos.unrealised_pnl(price)
            total_value += pos.cost_usdt + pos.unrealised_pnl(price)

        realised_pnl  = sum(t["pnl_usdt"] for t in self.closed_trades)
        total_pnl     = realised_pnl + unrealised
        total_pnl_pct = ((total_value - self.start_capital) / self.start_capital) * 100

        wins   = [t for t in self.closed_trades if t["pnl_usdt"] > 0]
        losses = [t for t in self.closed_trades if t["pnl_usdt"] <= 0]
        win_rate = (len(wins) / len(self.closed_trades) * 100) if self.closed_trades else 0.0

        drawdown = ((self.peak_capital - total_value) / self.peak_capital * 100) if self.peak_capital > 0 else 0.0

        return {
            "mode": self.mode,
            "capital": round(self.capital, 2),
            "total_value": round(total_value, 2),
            "start_capital": round(self.start_capital, 2),
            "peak_capital": round(self.peak_capital, 2),
            "realised_pnl": round(realised_pnl, 4),
            "unrealised_pnl": round(unrealised, 4),
            "total_pnl": round(total_pnl, 4),
            "total_pnl_pct": round(total_pnl_pct, 4),
            "drawdown_pct": round(drawdown, 4),
            "open_positions": len(self.positions),
            "total_trades": len(self.closed_trades),
            "win_rate": round(win_rate, 2),
            "wins": len(wins),
            "losses": len(losses),
        }

    def get_positions(self, prices: dict = None) -> list:
        prices = prices or {}
        return [p.to_dict(prices.get(p.symbol, 0.0)) for p in self.positions.values()]

    def get_recent_trades(self, limit: int = 50) -> list:
        return list(reversed(self.closed_trades[-limit:]))

    def get_pnl_history(self) -> list:
        """Return P&L snapshots for the current session only."""
        with get_session() as session:
            snaps = (
                session.query(PnLSnapshot)
                .filter(
                    PnLSnapshot.mode == self.mode,
                    PnLSnapshot.timestamp >= self.session_start,
                )
                .order_by(PnLSnapshot.timestamp)
                .all()
            )
            return [s.to_dict() for s in snaps]

    # ── Snapshots ─────────────────────────────────────────────────────────────

    def maybe_snapshot(self, prices: dict = None):
        """Call every engine cycle — saves a DB snapshot every N cycles."""
        self._cycle_count += 1
        if self._cycle_count % self.SNAPSHOT_EVERY_CYCLES == 0:
            self._save_pnl_snapshot(prices)

    def _save_pnl_snapshot(self, prices: dict = None):
        stats = self.get_stats(prices)
        snap = PnLSnapshot(
            capital=stats["total_value"],
            total_pnl=stats["total_pnl"],
            total_pnl_pct=stats["total_pnl_pct"],
            realized_pnl=stats["realised_pnl"],
            open_positions=stats["open_positions"],
            mode=self.mode,
        )
        try:
            with get_session() as session:
                session.add(snap)
                session.commit()
        except Exception as e:
            logger.warning(f"Snapshot save failed: {e}")

    # ── Persistence ───────────────────────────────────────────────────────────

    def _persist_trade(self, trade: dict):
        t = Trade(
            symbol=trade["symbol"],
            side=trade["side"],
            entry_price=trade["entry_price"],
            exit_price=trade["exit_price"],
            quantity=trade["quantity"],
            entry_time=datetime.fromisoformat(trade["entry_time"]),
            exit_time=datetime.fromisoformat(trade["exit_time"]),
            pnl_usdt=trade["pnl_usdt"],
            pnl_pct=trade["pnl_pct"],
            exit_reason=trade["exit_reason"],
            mode=trade["mode"],
        )
        try:
            with get_session() as session:
                session.add(t)
                session.commit()
        except Exception as e:
            logger.warning(f"Trade persist failed: {e}")

    def _save_state(self):
        state = {
            "capital": self.capital,
            "start_capital": self.start_capital,
            "peak_capital": self.peak_capital,
            "session_start": self.session_start.isoformat(),
            "mode": self.mode,
            "positions": {
                sym: {
                    "quantity":         p.quantity,
                    "entry_price":      p.entry_price,
                    "stop_loss":        p.stop_loss,
                    "take_profit":      p.take_profit,
                    "entry_time":       p.entry_time.isoformat(),
                    "score":            p.score,
                    "cost_usdt":        p.cost_usdt,
                    "max_price":        p.max_price,
                    "tp1":              p.tp1,
                    "partially_closed": p.partially_closed,
                    "stop_order_id":    p.stop_order_id,
                    "market":           p.market,
                }
                for sym, p in self.positions.items()
            },
            "closed_trades": self.closed_trades[-200:],  # keep last 200
        }
        try:
            self._state_file.parent.mkdir(exist_ok=True)
            self._state_file.write_text(json.dumps(state, indent=2))
        except Exception as e:
            logger.warning(f"State save failed: {e}")

    def _load_state(self):
        if not self._state_file.exists():
            return
        try:
            state = json.loads(self._state_file.read_text())
            self.capital       = state.get("capital", self.start_capital)
            self.start_capital = state.get("start_capital", self.start_capital)
            self.peak_capital  = state.get("peak_capital", self.capital)
            self.closed_trades = state.get("closed_trades", [])
            raw_ts = state.get("session_start")
            if raw_ts:
                parsed = datetime.fromisoformat(raw_ts)
                # Ensure naive UTC (SQLite stores naive datetimes)
                self.session_start = parsed.replace(tzinfo=None)

            for sym, p in state.get("positions", {}).items():
                self.positions[sym] = Position(
                    symbol=sym,
                    quantity=p["quantity"],
                    entry_price=p["entry_price"],
                    stop_loss=p["stop_loss"],
                    take_profit=p["take_profit"],
                    entry_time=datetime.fromisoformat(p["entry_time"]),
                    score=p.get("score", 0),
                    cost_usdt=p.get("cost_usdt", p["quantity"] * p["entry_price"]),
                    max_price=p.get("max_price", p["entry_price"]),
                    tp1=p.get("tp1", 0.0),
                    partially_closed=p.get("partially_closed", False),
                    stop_order_id=p.get("stop_order_id"),
                    market=p.get("market", "spot"),
                )
            logger.info(
                f"Portfolio loaded: ${self.capital:.2f} free, "
                f"{len(self.positions)} open positions"
            )
        except Exception as e:
            logger.warning(f"Could not load portfolio state: {e}")

    def reset(self, new_capital: float):
        """Hard reset — used from the dashboard."""
        self.capital       = new_capital
        self.start_capital = new_capital
        self.peak_capital  = new_capital
        self.positions     = {}
        self.closed_trades = []
        self._cycle_count  = 0
        self.session_start = datetime.utcnow()
        try:
            with get_session() as session:
                session.query(PnLSnapshot).filter(PnLSnapshot.mode == self.mode).delete()
                session.query(Trade).filter(Trade.mode == self.mode).delete()
                session.commit()
        except Exception as e:
            logger.warning(f"DB cleanup on reset failed: {e}")
        self._save_state()
        logger.info(f"Portfolio reset to ${new_capital:.2f}")
