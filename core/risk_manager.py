"""
Risk manager — the last gate before any order is placed.
Enforces kill switch, daily loss limit, position sizing, and cooldowns.
"""

import json
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path

from config import Config

logger = logging.getLogger("garypto.risk")


class RiskManager:
    """
    Stateful risk gate.  All checks run synchronously in the engine thread.
    State is persisted to JSON so kill-switch survives restarts.
    """

    def __init__(self):
        self._state_file = Path("data/risk_state.json")
        self.halted = False              # True = kill-switch triggered
        self.halt_reason = ""
        self.daily_pause_until: datetime | None = None
        # {symbol: datetime} — last trade time per symbol (for cooldown)
        self.last_trade_time: dict[str, datetime] = {}
        # {symbol: datetime} — extra cooldown after stop-loss
        self.loss_cooldown_until: dict[str, datetime] = {}
        self._load_state()

    # ── Main gate ─────────────────────────────────────────────────────────────

    def can_trade(self, symbol: str, portfolio_stats: dict) -> tuple[bool, str]:
        """
        Return (allowed: bool, reason: str).
        Call this before opening ANY position.
        """
        now = datetime.now(timezone.utc)

        # 1. Kill switch
        if self.halted:
            return False, f"HALTED: {self.halt_reason}"

        # 2. Daily pause
        if self.daily_pause_until and now < self.daily_pause_until:
            remaining = (self.daily_pause_until - now).seconds // 60
            return False, f"Daily loss limit reached — paused for {remaining} min"

        # 3. Global drawdown → trigger kill switch
        drawdown = portfolio_stats.get("drawdown_pct", 0.0)
        if drawdown >= Config.KILL_SWITCH_PCT * 100:
            self._trigger_kill_switch(f"Drawdown {drawdown:.1f}% ≥ {Config.KILL_SWITCH_PCT*100:.0f}%")
            return False, self.halt_reason

        # 4. Daily loss check
        total_pnl_pct = portfolio_stats.get("total_pnl_pct", 0.0)
        if total_pnl_pct <= -(Config.DAILY_LOSS_LIMIT_PCT * 100):
            self.daily_pause_until = now + timedelta(hours=6)
            reason = f"Daily loss limit {total_pnl_pct:.1f}% — pausing 6h"
            logger.warning(reason)
            self._save_state()
            return False, reason

        # 5. Max positions
        open_pos = portfolio_stats.get("open_positions", 0)
        if open_pos >= Config.MAX_POSITIONS:
            return False, f"Max positions ({Config.MAX_POSITIONS}) reached"

        # 6. Available capital
        capital = portfolio_stats.get("capital", 0.0)
        position_size = capital * Config.POSITION_SIZE_PCT
        if position_size < 11.0:
            return False, f"Insufficient capital for minimum position (${capital:.2f})"

        # 7. Symbol cooldown
        if symbol in self.last_trade_time:
            cooldown = timedelta(minutes=Config.TRADE_COOLDOWN_MINUTES)
            if now - self.last_trade_time[symbol] < cooldown:
                remaining = int((cooldown - (now - self.last_trade_time[symbol])).total_seconds() / 60)
                return False, f"{symbol} cooldown — {remaining} min remaining"

        # 8. Loss cooldown
        if symbol in self.loss_cooldown_until:
            if now < self.loss_cooldown_until[symbol]:
                remaining = int((self.loss_cooldown_until[symbol] - now).total_seconds() / 60)
                return False, f"{symbol} loss cooldown — {remaining} min remaining"

        return True, "OK"

    def check_portfolio_limits(self, portfolio_stats: dict) -> None:
        """
        Run kill-switch and daily pause checks every cycle, regardless of whether
        we're about to trade.  This ensures a large stop-loss that pushes drawdown
        over the limit triggers the kill-switch immediately, not on the next
        analyse-and-trade pass.
        """
        if self.halted:
            return
        now = datetime.now(timezone.utc)

        drawdown = portfolio_stats.get("drawdown_pct", 0.0)
        if drawdown >= Config.KILL_SWITCH_PCT * 100:
            self._trigger_kill_switch(
                f"Drawdown {drawdown:.1f}% ≥ {Config.KILL_SWITCH_PCT*100:.0f}%"
            )
            return

        total_pnl_pct = portfolio_stats.get("total_pnl_pct", 0.0)
        if total_pnl_pct <= -(Config.DAILY_LOSS_LIMIT_PCT * 100):
            if not self.daily_pause_until or now >= self.daily_pause_until:
                self.daily_pause_until = now + timedelta(hours=6)
                reason = f"Daily loss limit {total_pnl_pct:.1f}% — pausing 6h"
                logger.warning(reason)
                self._save_state()

    def calculate_position_size(self, capital: float) -> float:
        """Return USDT amount to spend on next trade."""
        return min(capital * Config.POSITION_SIZE_PCT, capital - 5.0)

    def record_trade(self, symbol: str):
        """Call after opening a position."""
        self.last_trade_time[symbol] = datetime.now(timezone.utc)
        self._save_state()

    def record_stop_loss(self, symbol: str):
        """Call after a stop-loss is hit — applies extra cooldown."""
        until = datetime.now(timezone.utc) + timedelta(minutes=Config.LOSS_COOLDOWN_MINUTES)
        self.loss_cooldown_until[symbol] = until
        self.last_trade_time[symbol] = datetime.now(timezone.utc)
        self._save_state()
        logger.info(f"[{symbol}] Stop-loss cooldown for {Config.LOSS_COOLDOWN_MINUTES} min")

    def reset(self):
        """Clear all state (called from dashboard reset)."""
        self.halted = False
        self.halt_reason = ""
        self.daily_pause_until = None
        self.last_trade_time = {}
        self.loss_cooldown_until = {}
        self._save_state()
        logger.info("Risk manager reset")

    def get_status(self) -> dict:
        now = datetime.now(timezone.utc)
        return {
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "daily_paused": self.daily_pause_until is not None and now < self.daily_pause_until,
            "daily_pause_until": self.daily_pause_until.isoformat() if self.daily_pause_until else None,
            "active_cooldowns": [
                sym for sym, t in self.last_trade_time.items()
                if (now - t).total_seconds() < Config.TRADE_COOLDOWN_MINUTES * 60
            ],
        }

    # ── Internal ──────────────────────────────────────────────────────────────

    def _trigger_kill_switch(self, reason: str):
        self.halted = True
        self.halt_reason = reason
        self._save_state()
        logger.critical(f"🚨 KILL SWITCH TRIGGERED: {reason}")

    def _save_state(self):
        state = {
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "daily_pause_until": self.daily_pause_until.isoformat() if self.daily_pause_until else None,
            "last_trade_time": {k: v.isoformat() for k, v in self.last_trade_time.items()},
            "loss_cooldown_until": {k: v.isoformat() for k, v in self.loss_cooldown_until.items()},
        }
        try:
            Path("data").mkdir(exist_ok=True)
            Path("data/risk_state.json").write_text(json.dumps(state, indent=2))
        except Exception as e:
            logger.warning(f"Risk state save failed: {e}")

    def _load_state(self):
        if not self._state_file.exists():
            return
        try:
            state = json.loads(self._state_file.read_text())
            self.halted = state.get("halted", False)
            self.halt_reason = state.get("halt_reason", "")
            if state.get("daily_pause_until"):
                self.daily_pause_until = datetime.fromisoformat(state["daily_pause_until"])
            for k, v in state.get("last_trade_time", {}).items():
                self.last_trade_time[k] = datetime.fromisoformat(v)
            for k, v in state.get("loss_cooldown_until", {}).items():
                self.loss_cooldown_until[k] = datetime.fromisoformat(v)
        except Exception as e:
            logger.warning(f"Risk state load failed: {e}")
