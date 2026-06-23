"""
Trading engine — the heart of Garypto.
Runs in a background thread, executes one cycle every 30 seconds.

Cycle steps
-----------
1. Fetch market data for all pairs (thread pool, parallel)
2. Check open positions for SL / TP / time-stop
3. If trading enabled: score all pairs with GaryMomentum
4. Run risk checks and open the best qualifying trade
5. Emit state update to dashboard via SocketIO
6. Sleep until next cycle
"""

import json
import logging
import time
import threading
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from binance.client import Client
from binance.exceptions import BinanceAPIException

from config import Config, setup_logging
from collectors.market_data import MarketDataCollector
from executors.order_executor import OrderExecutor
from core.portfolio import Portfolio
from core.risk_manager import RiskManager
from strategies.gary_momentum import GaryMomentum

logger = logging.getLogger("garypto.engine")


class Engine:
    """
    Single instance, shared with the Flask dashboard via the `engine` module-level var.
    All public methods are thread-safe for reads; writes happen only inside `run()`.
    """

    def __init__(self):
        self._socketio = None          # Set by dashboard after Flask init
        self._client: Optional[Client] = None
        self._collector: Optional[MarketDataCollector] = None
        self._executor: Optional[OrderExecutor] = None
        self._portfolio: Optional[Portfolio] = None
        self._risk: Optional[RiskManager] = None
        self._strategy = GaryMomentum()

        self.running = False
        self.trading_enabled = Config.TRADING_ENABLED
        self.mode = Config.TRADING_MODE   # "paper" | "live"
        self.api_connected = False        # True only when Binance auth is verified
        self.telegram_connected = False   # True only when bot token + chat ID are valid

        # Latest cached prices {symbol: price} — used by dashboard
        self._prices: dict = {}
        # Last thinking events (kept for new dashboard connections)
        self._last_thinking: list = []
        self._thinking_lock = threading.Lock()

        # BTC macro regime cache — refreshed every N cycles
        self._btc_regime: dict = {"trend": "unknown", "adx": 0.0, "ema_bullish": True}
        self._regime_cycle: int = 0
        self._last_regime_trend: str = "unknown"  # detect changes for Telegram alert

    # ── Engine state persistence ─────────────────────────────────────────────

    _ENGINE_STATE_FILE = Path("data/engine_state.json")

    def _save_engine_state(self):
        try:
            self._ENGINE_STATE_FILE.parent.mkdir(exist_ok=True)
            self._ENGINE_STATE_FILE.write_text(
                json.dumps({"trading_enabled": self.trading_enabled, "mode": self.mode})
            )
        except Exception as e:
            logger.warning(f"Could not save engine state: {e}")

    def _load_engine_state(self):
        """Restore trading_enabled and mode from the last session, unless CLI flags override."""
        if not self._ENGINE_STATE_FILE.exists():
            return
        try:
            state = json.loads(self._ENGINE_STATE_FILE.read_text())
            if not Config.FORCE_NO_TRADE:
                self.trading_enabled = bool(state.get("trading_enabled", self.trading_enabled))
            if not Config.MODE_EXPLICIT:
                saved_mode = state.get("mode")
                if saved_mode in ("paper", "live"):
                    self.mode = saved_mode
                    Config.TRADING_MODE = saved_mode
            logger.info(
                f"Restored engine state — trading={'ON' if self.trading_enabled else 'OFF'}, mode={self.mode}"
            )
        except Exception as e:
            logger.warning(f"Could not load engine state: {e}")

    # ── Startup ───────────────────────────────────────────────────────────────

    def initialize(self) -> bool:
        """Connect to Binance and set up all components. Returns True on success."""
        self._load_engine_state()   # Fluid restart: resume previous trading state
        self.api_connected = False

        # Guard: live mode requires explicit opt-in via env var
        if self.mode == "live" and Config.I_UNDERSTAND_LIVE_RISK != "yes":
            logger.critical(
                "LIVE mode blocked: set I_UNDERSTAND_LIVE_RISK=yes in .env "
                "after reading the risk controls in skill/SKILL.md."
            )
            self.mode = "paper"
            Config.TRADING_MODE = "paper"
            logger.warning("Forced to paper mode — I_UNDERSTAND_LIVE_RISK not set")

        # Try authenticated connection first
        if Config.BINANCE_API_KEY and Config.BINANCE_SECRET_KEY:
            try:
                testnet = Config.USE_TESTNET
                logger.info(
                    f"Connecting to Binance (authenticated, testnet={testnet})..."
                )
                client = Client(
                    Config.BINANCE_API_KEY,
                    Config.BINANCE_SECRET_KEY,
                    requests_params={"timeout": 10},
                    testnet=testnet,
                )
                client.ping()
                client.get_account()   # Verifies the keys are valid
                self._client = client
                self.api_connected = True
                logger.info("✅ Binance API authenticated")
            except BinanceAPIException as e:
                logger.warning(f"Binance auth failed ({e.status_code}): {e.message} — paper only")
            except Exception as e:
                logger.warning(f"Binance connection error: {e} — paper only")
            self._emit_connection_status()

        # Fallback: public-only client so paper mode still works
        if not self.api_connected:
            try:
                self._client = Client(
                    "", "", requests_params={"timeout": 10},
                    testnet=Config.USE_TESTNET,
                )
                self._client.ping()
                logger.info("Binance public endpoint reachable — paper mode only")
            except Exception as e:
                logger.error(f"Cannot reach Binance at all: {e}")
                return False
            self._emit_connection_status()

            if self.mode == "live":
                logger.warning("Forcing paper mode — no valid Binance credentials")
                self.mode = "paper"

        self._collector = MarketDataCollector(self._client)
        self._risk = RiskManager()

        if self.mode == "live":
            balance = self._collector.get_usdt_balance()
            logger.info(f"Live mode — USDT balance: ${balance:.2f}")
            capital = balance
            paper = False
        else:
            capital = Config.TESTNET_CAPITAL
            paper = True
            logger.info(f"Paper mode — simulated capital: ${capital:.2f}")

        self._portfolio = Portfolio(initial_capital=capital, mode=self.mode)
        self._executor = OrderExecutor(client=self._client, paper_mode=paper)

        # Check Telegram connectivity at startup
        self.telegram_connected = self._check_telegram()
        self._emit_connection_status()

        logger.info(
            f"Engine ready | mode={self.mode} | "
            f"binance={self.api_connected} | telegram={self.telegram_connected} | "
            f"capital=${capital:.2f}"
        )
        return True

    def recheck_api_connection(self) -> bool:
        """Re-verify Binance credentials after keys are updated via the dashboard."""
        if not Config.BINANCE_API_KEY or not Config.BINANCE_SECRET_KEY:
            self.api_connected = False
            self._emit_connection_status()
            return False
        try:
            client = Client(
                Config.BINANCE_API_KEY,
                Config.BINANCE_SECRET_KEY,
                requests_params={"timeout": 10},
            )
            client.get_account()
            self._client = client
            if self._collector:
                self._collector._client = client
            if self._executor:
                self._executor._client = client
            self.api_connected = True
            logger.info("✅ Binance API re-authenticated")
        except Exception as e:
            logger.warning(f"Binance re-auth failed: {e}")
            self.api_connected = False
        self._emit_connection_status()
        return self.api_connected

    def recheck_telegram_connection(self) -> bool:
        """Re-verify Telegram credentials after keys are updated via the dashboard."""
        self.telegram_connected = self._check_telegram()
        self._emit_connection_status()
        return self.telegram_connected

    def _check_telegram(self) -> bool:
        """Return True if the configured bot token and chat ID are reachable."""
        if not Config.TELEGRAM_BOT_TOKEN or not Config.TELEGRAM_CHAT_ID:
            return False
        try:
            url = f"https://api.telegram.org/bot{Config.TELEGRAM_BOT_TOKEN}/getMe"
            resp = requests.get(url, timeout=5)
            return resp.status_code == 200
        except Exception:
            return False

    def _emit_connection_status(self):
        """Push current connection flags to all dashboard clients immediately."""
        self._emit("connection_status", {
            "api_connected": self.api_connected,
            "telegram_connected": self.telegram_connected,
        })

    # ── Main loop ─────────────────────────────────────────────────────────────

    def run(self):
        """Blocking loop — run in a background thread from main.py."""
        if not self.initialize():
            logger.error("Initialization failed — engine will not start")
            return

        self.running = True
        logger.info("[Garypto] engine started")
        # Push connection status immediately so the dashboard badge is correct
        self._emit_connection_status()

        while self.running:
            try:
                self._run_cycle()
            except Exception as e:
                logger.error(f"Cycle error: {e}", exc_info=True)

            time.sleep(Config.CYCLE_SECONDS)

    def stop(self):
        self.running = False
        logger.info("Engine stopped")

    # ── Single cycle ─────────────────────────────────────────────────────────

    def _run_cycle(self):
        cycle_start = time.time()
        logger.debug("─── New cycle ───")

        # Snapshot risk state before the cycle so we can detect new events
        _was_halted = self._risk.halted
        _was_daily_paused = self._risk.daily_pause_until is not None

        # ── Step 1 : Fetch market data in parallel ───────────────────────────
        market_data = self._fetch_all(Config.TRADING_PAIRS)
        if not market_data:
            logger.warning("No market data received — skipping cycle")
            return

        # Update cached prices
        self._prices = {sym: d["price"] for sym, d in market_data.items()}

        # Fetch EUR/USDT rate for dashboard currency conversion
        try:
            eur_price = self._collector.get_price("EURUSDT")
            if eur_price:
                self._prices["EURUSDT"] = eur_price
        except Exception:
            pass

        # ── Step 2 : Check open positions for SL / TP / time-stop ────────────
        self._check_stops(market_data)

        # ── Step 2b : Kill-switch check (every cycle, catches SL-driven drawdown)
        _cycle_stats = self._portfolio.get_stats(self._prices)
        self._risk.check_portfolio_limits(_cycle_stats)

        # ── Step 2c : Refresh BTC regime every N cycles ───────────────────────
        self._regime_cycle += 1
        if self._regime_cycle % Config.REGIME_REFRESH_CYCLES == 1:
            self._refresh_btc_regime()

        # ── Step 3 : Analyse and trade (session + regime gate) ───────────────
        if self.trading_enabled and not self._risk.halted:
            if self._in_trading_session():
                self._analyse_and_trade(market_data)
            else:
                logger.debug("Outside trading session — skipping new entries")

        # Notify Telegram on newly triggered risk events
        if not _was_halted and self._risk.halted:
            self._flatten_all()          # close all positions when kill-switch fires
            self._send_telegram(f"🚨 KILL SWITCH\n{self._risk.halt_reason}")
        elif not _was_daily_paused and self._risk.daily_pause_until is not None:
            self._send_telegram("⚠️ Daily loss limit reached — trading paused for 6 hours")

        # ── Step 4 : Snapshot and dashboard update ───────────────────────────
        self._portfolio.maybe_snapshot(self._prices)
        self._emit_state_update()

        elapsed = time.time() - cycle_start
        logger.debug(f"Cycle done in {elapsed:.1f}s")

    # ── Data fetch ───────────────────────────────────────────────────────────

    def _fetch_all(self, symbols: list) -> dict:
        results = {}
        with ThreadPoolExecutor(max_workers=10) as pool:
            future_map = {
                pool.submit(self._collector.get_market_data, sym): sym
                for sym in symbols
            }
            for future in as_completed(future_map, timeout=25):
                sym = future_map[future]
                try:
                    data = future.result(timeout=Config.DATA_FETCH_TIMEOUT)
                    if data:
                        results[sym] = data
                except Exception as e:
                    logger.debug(f"Data fetch failed for {sym}: {e}")
        logger.debug(f"Fetched data for {len(results)}/{len(symbols)} pairs")
        return results

    # ── Stop-loss / take-profit monitoring ────────────────────────────────────

    def _check_stops(self, market_data: dict):
        state_dirty = False  # track if any trailing stop changed so we save once

        for symbol, pos in list(self._portfolio.positions.items()):
            price = market_data.get(symbol, {}).get("price")
            if price is None:
                price = self._collector.get_price(symbol)
            if price is None:
                continue

            bar_tag = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

            # ── Partial exit at TP1 (60 % profit lock-in, SL → breakeven) ────
            if pos.tp1 > 0 and not pos.partially_closed and price >= pos.tp1:
                partial_qty = pos.quantity * Config.PARTIAL_EXIT_PCT
                old_stop_id = pos.stop_order_id   # save before partial_close modifies pos

                # Sell 60% — don't cancel exchange stop here; we'll replace it below
                result = self._executor.sell(symbol, partial_qty, price,
                                              bar_tag=bar_tag, market=pos.market)
                fee = result.fee_usdt if result else 0.0
                partial = self._portfolio.partial_close_position(
                    symbol, price, partial_qty, fee
                )
                if partial:
                    state_dirty = True
                    # Replace exchange stop: cancel old (full qty at original SL),
                    # place new (remaining 40% at breakeven).
                    new_stop_id = self._executor.replace_exchange_stop(
                        symbol=symbol,
                        old_stop_id=old_stop_id,
                        new_qty=pos.quantity,           # pos.quantity already reduced
                        new_stop_price=pos.entry_price, # SL moved to breakeven
                        market=pos.market,
                        ref_id=bar_tag,
                    )
                    pos.stop_order_id = new_stop_id     # may be None in paper mode

                    self._emit("partial_trade", partial)
                    self._send_telegram(
                        f"🎯 PARTIAL TP1 {symbol} | "
                        f"{partial['pnl_pct']:+.2f}% on 60% | "
                        f"@ ${price:.4f} | SL → breakeven | "
                        f"TP2 still open @ ${partial['tp2']:.4f}"
                    )
                continue  # skip SL/TP/time checks this cycle

            # ── Trailing stop update (before exit checks) ─────────────────────
            if price >= pos.entry_price * (1 + Config.TRAILING_TRIGGER_PCT):
                if price > pos.max_price:
                    pos.max_price = price
                trail_sl = max(
                    pos.entry_price,
                    pos.max_price * (1 - Config.TRAILING_DISTANCE_PCT),
                )
                if trail_sl > pos.stop_loss:
                    logger.debug(
                        f"[{symbol}] trailing SL {pos.stop_loss:.6f} → {trail_sl:.6f}"
                    )
                    pos.stop_loss = trail_sl
                    state_dirty = True

            exit_reason = None

            if price <= pos.stop_loss:
                exit_reason = "STOP_LOSS"
            elif price >= pos.take_profit:
                exit_reason = "TAKE_PROFIT"
            elif pos.age_hours() >= Config.TIME_STOP_HOURS:
                exit_reason = "TIME_STOP"

            if exit_reason:
                # Cancel resting exchange stop before selling to prevent double-exit
                result = self._executor.sell(
                    symbol, pos.quantity, price,
                    cancel_stop_id=pos.stop_order_id,
                    bar_tag=bar_tag,
                    market=pos.market,
                )
                fee = result.fee_usdt if result else 0.0
                trade = self._portfolio.close_position(symbol, price, exit_reason, fee)

                if exit_reason == "STOP_LOSS":
                    self._risk.record_stop_loss(symbol)
                else:
                    self._risk.record_trade(symbol)

                if trade:
                    self._emit("trade_closed", trade)
                    if exit_reason == "TIME_STOP":
                        close_emoji = "⏰"
                    elif trade['pnl_usdt'] >= 0:
                        close_emoji = "✅"
                    else:
                        close_emoji = "❌"
                    partial_note = " (after partial TP1)" if pos.partially_closed else ""
                    self._send_telegram(
                        f"{close_emoji} CLOSED {symbol} | {exit_reason}{partial_note} | "
                        f"P&L: {trade['pnl_usdt']:+.2f} USDT ({trade['pnl_pct']:+.2f}%)"
                    )
                    state_dirty = False  # close_position already saved state

        if state_dirty:
            self._portfolio._save_state()

    # ── Signal analysis and order placement ──────────────────────────────────

    def _analyse_and_trade(self, market_data: dict):
        stats = self._portfolio.get_stats(self._prices)
        candidates = []

        # Regime-adjusted threshold and size factor
        regime_threshold  = self._regime_threshold()
        regime_size_factor = self._regime_size_factor()

        self._clear_thinking()
        self._emit("thinking_start", {"pairs": list(market_data.keys())})

        for symbol, data in market_data.items():
            # Skip if already holding this symbol
            if symbol in self._portfolio.positions:
                continue

            # Tier correlation cap: max N positions per market-cap tier
            if not self._tier_slot_available(symbol):
                continue

            # Quick risk pre-check to avoid useless analysis
            allowed, _ = self._risk.can_trade(symbol, stats)
            if not allowed:
                continue

            signal = self._strategy.analyze(
                symbol=symbol,
                data=data,
                thinking_cb=self._on_thinking,
            )
            if signal:
                candidates.append(signal)

        if not candidates:
            self._emit("thinking_end", {"result": "No signals above threshold"})
            return

        # Pick the highest-scoring candidate
        best = max(candidates, key=lambda s: s.score)
        logger.info(f"Best signal: {best.symbol} score={best.score} (regime threshold: {regime_threshold})")

        # Apply regime threshold (higher bar in ranging/bear markets)
        if best.score < regime_threshold:
            self._emit("thinking_end", {
                "result": f"Score {best.score} below regime threshold {regime_threshold} ({self._btc_regime['trend']})"
            })
            return

        allowed, reason = self._risk.can_trade(best.symbol, stats)
        if not allowed:
            self._emit("thinking_end", {"result": f"Risk check failed: {reason}"})
            logger.info(f"Trade blocked: {reason}")
            return

        # Calculate position size — scaled by regime factor
        position_usdt = self._risk.calculate_position_size(stats["capital"]) * regime_size_factor
        bar_tag = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
        market  = "futures" if best.symbol in Config.FUTURES_PAIRS else "spot"

        result = self._executor.buy(
            best.symbol, position_usdt, best.entry_price,
            stop_price=best.stop_loss,
            bar_tag=bar_tag,
            market=market,
        )

        if result:
            self._portfolio.open_position(
                symbol=best.symbol,
                quantity=result.quantity,
                entry_price=result.price,
                stop_loss=best.stop_loss,
                take_profit=best.take_profit,
                cost_usdt=result.quantity * result.price + result.fee_usdt,
                score=best.score,
                tp1=best.tp1,
                stop_order_id=result.stop_order_id,
                market=result.market,
            )
            self._risk.record_trade(best.symbol)

            trade_event = {
                "symbol":      best.symbol,
                "entry_price": result.price,
                "quantity":    result.quantity,
                "stop_loss":   best.stop_loss,
                "take_profit": best.take_profit,
                "tp1":         best.tp1,
                "score":       best.score,
                "reasoning":   best.reasoning,
                "is_paper":    result.is_paper,
                "mode":        self.mode,
            }
            self._emit("trade_opened", trade_event)
            self._emit("thinking_end", {
                "result": f"✅ Opened {best.symbol} @ ${result.price:.4f} (score {best.score}/100)"
            })
            self._send_telegram(
                f"🚪 OPENED {best.symbol} | score {best.score}/100 | "
                f"entry ${result.price:.4f} | SL ${best.stop_loss:.4f} | "
                f"TP1 ${best.tp1:.4f} | TP2 ${best.take_profit:.4f} | "
                f"{'📄 PAPER' if result.is_paper else '💰 LIVE'}"
            )
        else:
            self._emit("thinking_end", {"result": f"Order failed for {best.symbol}"})

    # ── Emergency flatten ────────────────────────────────────────────────────

    def _flatten_all(self):
        """
        Close every open position at market price.
        Called when the kill-switch trips (max-drawdown breach).
        Cancels resting exchange stops before selling to prevent double-exits.
        """
        symbols = list(self._portfolio.positions.keys())
        if not symbols:
            return
        logger.critical(f"_flatten_all: liquidating {len(symbols)} position(s) — kill-switch")
        bar_tag = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

        for symbol in symbols:
            pos = self._portfolio.positions.get(symbol)
            if pos is None:
                continue
            price = self._prices.get(symbol)
            if price is None:
                price = self._collector.get_price(symbol)
            if price is None:
                logger.error(
                    f"_flatten_all: cannot get price for {symbol} — "
                    "MANUAL ACTION REQUIRED on Binance"
                )
                continue

            result = self._executor.sell(
                symbol, pos.quantity, price,
                cancel_stop_id=pos.stop_order_id,
                bar_tag=bar_tag,
                market=pos.market,
            )
            fee   = result.fee_usdt if result else 0.0
            trade = self._portfolio.close_position(symbol, price, "KILL_SWITCH", fee)
            if trade:
                self._send_telegram(
                    f"🚨 FLATTEN {symbol} | kill-switch | "
                    f"P&L: {trade['pnl_usdt']:+.2f} USDT ({trade['pnl_pct']:+.2f}%)"
                )

    # ── Consolidate to USDT (live mode startup) ───────────────────────────────

    def consolidate_to_usdt(self) -> float:
        """
        Sell all non-USDT spot balances to USDT.
        Returns final USDT balance.
        """
        if self.mode != "live":
            logger.warning("consolidate_to_usdt called in paper mode — ignored")
            return self._portfolio.capital

        balances = self._collector.get_all_balances()
        logger.info(f"Consolidating to USDT. Current balances: {balances}")
        self._emit("status", {"message": "Converting all assets to USDT..."})

        for asset, amount in balances.items():
            if asset in ("USDT", "NFT", "LDUSDT"):
                continue
            symbol = f"{asset}USDT"
            try:
                price = self._collector.get_price(symbol)
                if price is None:
                    continue
                value = amount * price
                if value < 11.0:
                    continue
                result = self._executor.sell(symbol, amount, price)
                if result:
                    logger.info(f"Converted {amount} {asset} → ${result.quantity * result.price:.2f} USDT")
            except Exception as e:
                logger.warning(f"Could not convert {asset}: {e}")

        final_balance = self._collector.get_usdt_balance()
        self._portfolio.reset(final_balance)
        logger.info(f"Consolidation done. USDT balance: ${final_balance:.2f}")
        return final_balance

    # ── Dashboard controls ────────────────────────────────────────────────────

    def start_trading(self):
        self.trading_enabled = True
        self._save_engine_state()
        logger.info("Trading ENABLED")
        self._emit("status", {"trading": True, "message": "Trading started"})

    def stop_trading(self):
        self.trading_enabled = False
        self._save_engine_state()
        logger.info("Trading DISABLED")
        self._emit("status", {"trading": False, "message": "Trading stopped"})

    def set_mode(self, mode: str):
        """Switch between 'paper' and 'live'. Stops trading first."""
        if mode not in ("paper", "live"):
            return
        if mode == "live" and not self.api_connected:
            self._emit("status", {"error": "Live mode requires a valid Binance API connection"})
            logger.warning("Switch to live blocked — API not connected")
            return
        old_mode  = self.mode
        old_stats = self._portfolio.get_stats(self._prices)
        self.stop_trading()
        self.mode = mode
        Config.TRADING_MODE = mode
        paper = (mode == "paper")
        self._executor.set_paper_mode(paper)
        capital = self._collector.get_usdt_balance() if mode == "live" else Config.TESTNET_CAPITAL
        self._portfolio = Portfolio(initial_capital=capital, mode=mode)
        self._risk.reset()
        self._clear_thinking()
        self._save_engine_state()
        logger.info(f"Mode set to {mode}")
        self._emit("status", {"mode": mode, "message": f"Switched to {mode} mode"})
        old_label = "📄 Paper" if old_mode == "paper" else "⚡ Live"
        new_label = "📄 Paper" if mode == "paper" else "⚡ Live"
        self._send_telegram(
            f"🔄 Mode Switch: {old_label} → {new_label}\n\n"
            f"📊 {old_label} Session Summary\n"
            f"Capital: ${old_stats['capital']:.2f}\n"
            f"P&L: {old_stats['total_pnl']:+.2f} USDT ({old_stats['total_pnl_pct']:+.2f}%)\n"
            f"Trades: {old_stats['total_trades']} "
            f"({old_stats['wins']}W / {old_stats['losses']}L) — "
            f"Win rate: {old_stats['win_rate']:.1f}%\n\n"
            f"▶️ Now in {new_label} mode"
        )

    def set_paper_capital(self, amount: float):
        """Reset paper portfolio with a new starting capital."""
        if self.mode != "paper":
            return
        self._portfolio.reset(amount)
        self._risk.reset()
        logger.info(f"Paper capital set to ${amount:.2f}")
        self._emit("status", {"message": f"Paper capital reset to ${amount:.2f}"})

    # ── Regime / session helpers ──────────────────────────────────────────────

    def _in_trading_session(self) -> bool:
        """Return True if the current UTC hour is inside a configured trading window."""
        hour = datetime.now(timezone.utc).hour
        return any(start <= hour < end for start, end in Config.TRADE_SESSIONS)

    def _refresh_btc_regime(self):
        """Fetch BTC 1h data and update the cached regime. Sends Telegram on regime change."""
        if not self._collector:
            return
        new_regime = self._collector.get_btc_regime()
        self._btc_regime = new_regime
        trend = new_regime.get("trend", "unknown")
        adx   = new_regime.get("adx", 0.0)
        logger.info(f"BTC regime: {trend.upper()}  ADX={adx:.1f}")
        if trend != self._last_regime_trend and self._last_regime_trend != "unknown":
            emojis = {"bull": "🟢", "bear": "🔴", "ranging": "🟡", "unknown": "⚪"}
            self._send_telegram(
                f"{emojis.get(trend,'⚪')} BTC regime changed: {self._last_regime_trend.upper()} → {trend.upper()} "
                f"(ADX {adx:.1f})"
            )
        self._last_regime_trend = trend

    def _regime_size_factor(self) -> float:
        """Position-size multiplier based on current BTC regime."""
        trend = self._btc_regime.get("trend", "unknown")
        adx   = self._btc_regime.get("adx", 25.0)
        if trend == "bull" and adx >= Config.ADX_MIN_TRENDING:
            return Config.REGIME_SIZE_BULL
        if trend == "ranging" or adx < Config.ADX_MIN_TRENDING:
            return Config.REGIME_SIZE_RANGING
        if trend == "bear":
            return Config.REGIME_SIZE_BEAR
        return Config.REGIME_SIZE_UNKNOWN

    def _regime_threshold(self) -> int:
        """Minimum score required in the current regime."""
        trend = self._btc_regime.get("trend", "unknown")
        adx   = self._btc_regime.get("adx", 25.0)
        base  = Config.ENTRY_THRESHOLD
        if trend == "bull" and adx >= Config.ADX_MIN_TRENDING:
            return base
        if trend == "ranging" or adx < Config.ADX_MIN_TRENDING:
            return base + Config.REGIME_THRESHOLD_BUMP_RANGING
        if trend == "bear":
            return base + Config.REGIME_THRESHOLD_BUMP_BEAR
        return base + Config.REGIME_THRESHOLD_BUMP_UNKNOWN

    def _get_tier(self, symbol: str) -> str:
        for tier, symbols in Config.MARKET_CAP_TIERS.items():
            if symbol in symbols:
                return tier
        return "other"

    def _tier_slot_available(self, symbol: str) -> bool:
        """Return True if the market-cap tier for this symbol still has capacity."""
        tier = self._get_tier(symbol)
        count = sum(1 for s in self._portfolio.positions if self._get_tier(s) == tier)
        return count < Config.MAX_POSITIONS_PER_TIER

    def get_full_state(self) -> dict:
        """Snapshot of everything — used when a new browser tab connects."""
        prices = dict(self._prices)
        stats = self._portfolio.get_stats(prices)
        api_weight = self._collector.api_weight if self._collector else 0
        return {
            "mode": self.mode,
            "trading_enabled": self.trading_enabled,
            "api_connected": self.api_connected,
            "telegram_connected": self.telegram_connected,
            "stats": stats,
            "positions": self._portfolio.get_positions(prices),
            "recent_trades": self._portfolio.get_recent_trades(50),
            "pnl_history": self._portfolio.get_pnl_history(),
            "prices": prices,
            "risk": self._risk.get_status(),
            "api_weight": api_weight,
            "api_weight_limit": Config.API_WEIGHT_LIMIT,
            "capital_tier": Config.capital_tier(stats.get("total_value", 0)),
            "strategy": {
                "name": GaryMomentum.NAME,
                "version": GaryMomentum.VERSION,
                "description": GaryMomentum.STRATEGY_DESCRIPTION,
                "entry_threshold": Config.ENTRY_THRESHOLD,
                "stop_loss_pct": Config.STOP_LOSS_PCT * 100,
                "take_profit_pct": Config.TAKE_PROFIT_PCT * 100,
                "partial_exit_pct": Config.PARTIAL_EXIT_PCT * 100,
                "time_stop_hours": Config.TIME_STOP_HOURS,
                "position_size_pct": Config.POSITION_SIZE_PCT * 100,
                "regime": self._btc_regime,
                "in_session": self._in_trading_session(),
                "regime_threshold": self._regime_threshold(),
                "regime_size_factor": round(self._regime_size_factor(), 2),
            },
            "last_thinking": self._last_thinking[-30:],
        }

    # ── SocketIO helpers ─────────────────────────────────────────────────────

    def set_socketio(self, socketio):
        self._socketio = socketio

    def _emit(self, event: str, data: dict):
        if self._socketio:
            try:
                self._socketio.emit(event, data)
            except Exception as e:
                logger.debug(f"SocketIO emit failed: {e}")

    def _emit_state_update(self):
        prices = dict(self._prices)
        stats = self._portfolio.get_stats(prices)
        api_weight = self._collector.api_weight if self._collector else 0
        self._emit("portfolio_update", {
            "stats": stats,
            "positions": self._portfolio.get_positions(prices),
            "prices": {k: round(v, 8) for k, v in prices.items()},
            "risk": self._risk.get_status(),
            "trading_enabled": self.trading_enabled,
            "mode": self.mode,
            "api_connected": self.api_connected,
            "telegram_connected": self.telegram_connected,
            "api_weight": api_weight,
            "api_weight_limit": Config.API_WEIGHT_LIMIT,
            "capital_tier": Config.capital_tier(stats.get("total_value", 0)),
            "strategy": {
                "name": GaryMomentum.NAME,
                "entry_threshold": Config.ENTRY_THRESHOLD,
                "time_stop_hours": Config.TIME_STOP_HOURS,
                "position_size_pct": Config.POSITION_SIZE_PCT * 100,
                "regime": self._btc_regime,
                "in_session": self._in_trading_session(),
                "regime_threshold": self._regime_threshold(),
                "regime_size_factor": round(self._regime_size_factor(), 2),
            },
        })

    def _on_thinking(self, event: dict):
        with self._thinking_lock:
            event["ts"] = datetime.now(timezone.utc).isoformat()
            self._last_thinking.append(event)
            if len(self._last_thinking) > 200:
                self._last_thinking = self._last_thinking[-200:]
        self._emit("thinking", event)

    def _clear_thinking(self):
        with self._thinking_lock:
            self._last_thinking = []
        self._emit("thinking_clear", {})

    # ── Telegram notifications ────────────────────────────────────────────────

    def _send_telegram(self, text: str):
        token = Config.TELEGRAM_BOT_TOKEN
        chat  = Config.TELEGRAM_CHAT_ID
        if not token or not chat:
            return
        try:
            stats = self._portfolio.get_stats(self._prices) if self._portfolio else {}
            capital   = stats.get("total_value") or stats.get("capital") or 0
            pnl       = stats.get("total_pnl", 0)
            pnl_pct   = stats.get("total_pnl_pct", 0)
            win_rate  = stats.get("win_rate", 0)
            footer = (
                f"\n─────────────────\n"
                f"💰 Capital: ${capital:.2f}\n"
                f"📊 P&L: {pnl:+.2f} USDT ({pnl_pct:+.2f}%)\n"
                f"🎯 Win Rate: {win_rate:.1f}%"
            )
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            requests.post(url, json={"chat_id": chat, "text": text + footer}, timeout=5)
        except Exception:
            pass


# Module-level singleton — imported by dashboard and main
engine = Engine()
