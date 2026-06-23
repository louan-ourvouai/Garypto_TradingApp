"""
Order executor — places BUY / SELL market orders on Binance Spot or USD-M Futures.

Safety features
---------------
- Paper mode: all orders are simulated, zero API calls.
- Idempotent client order IDs: `newClientOrderId` derived from a deterministic hash
  so retries on network timeout never double-fill.
- Exchange-side stop orders: after every live BUY a resting STOP_LOSS (spot) or
  STOP_MARKET (futures) is placed immediately so positions are protected even if
  the bot crashes.
- Cancel before exit: resting stop is cancelled before a managed sell to prevent
  a double-exit race.
- Futures path: isolated margin + configured leverage set per symbol on first use;
  exits use reduceOnly=True so a closing order can't flip into a new short.
"""

import hashlib
import math
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from binance.client import Client
from binance.exceptions import BinanceAPIException

from config import Config

logger = logging.getLogger("garypto.executor")

BINANCE_FEE = 0.001  # 0.1% taker fee per side (spot default)


@dataclass
class OrderResult:
    symbol: str
    side: str           # "BUY" | "SELL"
    quantity: float
    price: float
    fee_usdt: float
    order_id: Optional[str]
    is_paper: bool
    timestamp: datetime
    stop_order_id: Optional[str] = None   # client order ID of resting STOP on exchange
    market: str = "spot"                  # "spot" | "futures"

    def to_dict(self) -> dict:
        return {
            "symbol":        self.symbol,
            "side":          self.side,
            "quantity":      self.quantity,
            "price":         self.price,
            "fee_usdt":      round(self.fee_usdt, 6),
            "order_id":      self.order_id,
            "stop_order_id": self.stop_order_id,
            "market":        self.market,
            "is_paper":      self.is_paper,
            "timestamp":     self.timestamp.isoformat(),
        }


class OrderExecutor:
    """
    Wraps Binance order placement.

    Paper mode  = simulates fills without touching the API.
    Live spot   = real market orders + resting STOP_LOSS on exchange.
    Live futures = real market orders + resting STOP_MARKET (reduceOnly) on exchange.
    """

    def __init__(self, client: Client, paper_mode: bool):
        self._client = client
        self._paper = paper_mode
        # {market:symbol -> {"step_size", "tick_size", "min_notional"}}
        self._filters: dict = {}
        # Symbols whose futures margin type + leverage have been configured this session
        self._futures_setup_done: set = set()

    # ── Public API ────────────────────────────────────────────────────────────

    def buy(
        self,
        symbol: str,
        usdt_amount: float,
        current_price: float,
        stop_price: float = 0.0,
        bar_tag: str = "",
        market: str = "spot",
    ) -> Optional[OrderResult]:
        """
        Open a long position.
        stop_price : if > 0, a resting stop order is placed on the exchange (live only).
        bar_tag    : deterministic string (e.g. minute timestamp) used for idempotent IDs.
        market     : "spot" or "futures".
        """
        filters = self._get_filters(symbol, market)
        quantity = self._round_quantity(usdt_amount / current_price, filters["step_size"])
        notional = quantity * current_price
        min_notional = filters["min_notional"]

        if notional < min_notional:
            logger.error(
                f"[{symbol}] BUY blocked: notional ${notional:.2f} < "
                f"Binance min ${min_notional:.2f} — "
                f"increase POSITION_SIZE_PCT or reduce MAX_POSITIONS "
                f"(usdt_amount=${usdt_amount:.2f}, price=${current_price:.4f})"
            )
            return None

        if notional < min_notional * 1.20:
            logger.warning(
                f"[{symbol}] Notional ${notional:.2f} is within 20% of min "
                f"${min_notional:.2f} — capital is running low"
            )

        if self._paper:
            return self._paper_fill(symbol, "BUY", quantity, current_price, market=market)

        if market == "futures":
            return self._live_futures_buy(symbol, quantity, stop_price, bar_tag)
        return self._live_spot_buy(symbol, quantity, stop_price, bar_tag)

    def sell(
        self,
        symbol: str,
        quantity: float,
        current_price: float,
        cancel_stop_id: Optional[str] = None,
        bar_tag: str = "",
        market: str = "spot",
    ) -> Optional[OrderResult]:
        """
        Close a long position.
        cancel_stop_id : client order ID of a resting stop to cancel before selling.
                         Prevents a double-exit race when the bot manages the exit.
        """
        filters = self._get_filters(symbol, market)
        quantity = self._round_quantity(quantity, filters["step_size"])
        notional = quantity * current_price
        min_notional = filters["min_notional"]

        if quantity <= 0:
            logger.error(f"[{symbol}] SELL blocked: quantity rounds to zero (step={filters['step_size']})")
            return None

        if notional < min_notional:
            logger.error(
                f"[{symbol}] SELL blocked: notional ${notional:.2f} < "
                f"Binance min ${min_notional:.2f} "
                f"(qty={quantity:.6f} @ ${current_price:.4f})"
            )
            return None

        if self._paper:
            return self._paper_fill(symbol, "SELL", quantity, current_price, market=market)

        if market == "futures":
            return self._live_futures_sell(symbol, quantity, cancel_stop_id, bar_tag)
        return self._live_spot_sell(symbol, quantity, cancel_stop_id, bar_tag)

    def replace_exchange_stop(
        self,
        symbol: str,
        old_stop_id: Optional[str],
        new_qty: float,
        new_stop_price: float,
        market: str = "spot",
        ref_id: str = "tp1",
    ) -> Optional[str]:
        """
        Cancel the old resting stop and place a new one at a different price/qty.
        Used after TP1 partial exit to move the stop to breakeven for the remainder.
        Returns the new stop's client order ID, or None in paper mode / on failure.
        """
        if self._paper:
            return None
        if old_stop_id:
            self._cancel_exchange_stop(symbol, old_stop_id, market)
        return self._place_exchange_stop(symbol, new_qty, new_stop_price, market, ref_id)

    def set_paper_mode(self, paper: bool):
        self._paper = paper

    # ── Idempotent order ID generation ───────────────────────────────────────

    @staticmethod
    def make_order_id(prefix: str, symbol: str, tag: str) -> str:
        """Deterministic client order ID (max 36 chars).  Same inputs → same ID."""
        raw = f"{prefix}:{symbol}:{tag}"
        return ("gary_" + hashlib.sha256(raw.encode()).hexdigest()[:28])[:36]

    # ── Spot live execution ───────────────────────────────────────────────────

    def _live_spot_buy(self, symbol: str, quantity: float,
                       stop_price: float, bar_tag: str) -> Optional[OrderResult]:
        entry_coid = self.make_order_id("entry", symbol, bar_tag) if bar_tag else ""
        try:
            kwargs: dict = {
                "symbol":   symbol,
                "side":     Client.SIDE_BUY,
                "type":     Client.ORDER_TYPE_MARKET,
                "quantity": quantity,
            }
            if entry_coid:
                kwargs["newClientOrderId"] = entry_coid

            order      = self._client.create_order(**kwargs)
            fill_price = float(order["fills"][0]["price"]) if order.get("fills") else 0.0
            fill_qty   = float(order["executedQty"])
            fee        = fill_price * fill_qty * BINANCE_FEE
            order_id   = str(order["orderId"])

            logger.info(f"[LIVE BUY] {symbol} qty={fill_qty} price={fill_price:.4f} fee=${fee:.4f}")

            stop_coid = None
            if stop_price > 0 and fill_qty > 0:
                stop_coid = self._place_exchange_stop(symbol, fill_qty, stop_price, "spot", order_id)
                if stop_coid is None:
                    logger.critical(
                        f"[{symbol}] Exchange stop placement FAILED — position is UNPROTECTED. "
                        "Set a manual stop-loss on Binance immediately."
                    )

            return OrderResult(
                symbol=symbol, side="BUY", quantity=fill_qty, price=fill_price,
                fee_usdt=fee, order_id=order_id, is_paper=False,
                timestamp=datetime.now(timezone.utc),
                stop_order_id=stop_coid, market="spot",
            )

        except BinanceAPIException as e:
            logger.error(f"[LIVE BUY] {symbol} Binance error {e.status_code}: {e.message}")
            return None
        except Exception as e:
            logger.error(f"[LIVE BUY] {symbol} unexpected error: {e}")
            return None

    def _live_spot_sell(self, symbol: str, quantity: float,
                        cancel_stop_id: Optional[str], bar_tag: str) -> Optional[OrderResult]:
        # Cancel resting stop FIRST — prevents exchange stop from firing concurrently
        if cancel_stop_id:
            self._cancel_exchange_stop(symbol, cancel_stop_id, "spot")

        sell_coid = self.make_order_id("exit", symbol, bar_tag) if bar_tag else ""
        try:
            kwargs: dict = {
                "symbol":   symbol,
                "side":     Client.SIDE_SELL,
                "type":     Client.ORDER_TYPE_MARKET,
                "quantity": quantity,
            }
            if sell_coid:
                kwargs["newClientOrderId"] = sell_coid

            order      = self._client.create_order(**kwargs)
            fill_price = float(order["fills"][0]["price"]) if order.get("fills") else 0.0
            fill_qty   = float(order["executedQty"])
            fee        = fill_price * fill_qty * BINANCE_FEE

            logger.info(f"[LIVE SELL] {symbol} qty={fill_qty} price={fill_price:.4f} fee=${fee:.4f}")

            return OrderResult(
                symbol=symbol, side="SELL", quantity=fill_qty, price=fill_price,
                fee_usdt=fee, order_id=str(order["orderId"]), is_paper=False,
                timestamp=datetime.now(timezone.utc), market="spot",
            )

        except BinanceAPIException as e:
            logger.error(f"[LIVE SELL] {symbol} Binance error {e.status_code}: {e.message}")
            return None
        except Exception as e:
            logger.error(f"[LIVE SELL] {symbol} unexpected error: {e}")
            return None

    # ── Futures live execution ────────────────────────────────────────────────

    def _live_futures_buy(self, symbol: str, quantity: float,
                          stop_price: float, bar_tag: str) -> Optional[OrderResult]:
        self._ensure_futures_setup(symbol)
        entry_coid = self.make_order_id("fentry", symbol, bar_tag) if bar_tag else ""
        try:
            kwargs: dict = {
                "symbol":   symbol,
                "side":     "BUY",
                "type":     "MARKET",
                "quantity": quantity,
            }
            if entry_coid:
                kwargs["newClientOrderId"] = entry_coid

            order      = self._client.futures_create_order(**kwargs)
            fill_price = float(order.get("avgPrice") or order.get("price") or 0)
            fill_qty   = float(order["executedQty"])
            fee        = fill_price * fill_qty * BINANCE_FEE
            order_id   = str(order["orderId"])

            logger.info(f"[LIVE FUTURES BUY] {symbol} qty={fill_qty} price={fill_price:.4f} fee=${fee:.4f}")

            stop_coid = None
            if stop_price > 0 and fill_qty > 0:
                stop_coid = self._place_exchange_stop(symbol, fill_qty, stop_price, "futures", order_id)
                if stop_coid is None:
                    logger.critical(
                        f"[{symbol}] Futures exchange stop placement FAILED — position is UNPROTECTED."
                    )

            return OrderResult(
                symbol=symbol, side="BUY", quantity=fill_qty, price=fill_price,
                fee_usdt=fee, order_id=order_id, is_paper=False,
                timestamp=datetime.now(timezone.utc),
                stop_order_id=stop_coid, market="futures",
            )

        except BinanceAPIException as e:
            logger.error(f"[LIVE FUTURES BUY] {symbol} Binance error {e.status_code}: {e.message}")
            return None
        except Exception as e:
            logger.error(f"[LIVE FUTURES BUY] {symbol} unexpected error: {e}")
            return None

    def _live_futures_sell(self, symbol: str, quantity: float,
                           cancel_stop_id: Optional[str], bar_tag: str) -> Optional[OrderResult]:
        if cancel_stop_id:
            self._cancel_exchange_stop(symbol, cancel_stop_id, "futures")

        sell_coid = self.make_order_id("fexit", symbol, bar_tag) if bar_tag else ""
        try:
            kwargs: dict = {
                "symbol":     symbol,
                "side":       "SELL",
                "type":       "MARKET",
                "quantity":   quantity,
                "reduceOnly": True,
            }
            if sell_coid:
                kwargs["newClientOrderId"] = sell_coid

            order      = self._client.futures_create_order(**kwargs)
            fill_price = float(order.get("avgPrice") or order.get("price") or 0)
            fill_qty   = float(order["executedQty"])
            fee        = fill_price * fill_qty * BINANCE_FEE

            logger.info(f"[LIVE FUTURES SELL] {symbol} qty={fill_qty} price={fill_price:.4f} fee=${fee:.4f}")

            return OrderResult(
                symbol=symbol, side="SELL", quantity=fill_qty, price=fill_price,
                fee_usdt=fee, order_id=str(order["orderId"]), is_paper=False,
                timestamp=datetime.now(timezone.utc), market="futures",
            )

        except BinanceAPIException as e:
            logger.error(f"[LIVE FUTURES SELL] {symbol} Binance error {e.status_code}: {e.message}")
            return None
        except Exception as e:
            logger.error(f"[LIVE FUTURES SELL] {symbol} unexpected error: {e}")
            return None

    # ── Exchange stop helpers ─────────────────────────────────────────────────

    def _place_exchange_stop(self, symbol: str, qty: float, stop_price: float,
                              market: str, ref_id: str) -> Optional[str]:
        """Place a resting STOP_LOSS (spot) or STOP_MARKET (futures) on the exchange."""
        stop_coid = self.make_order_id("stop", symbol, ref_id)
        filters   = self._get_filters(symbol, market)
        rounded_stop = self._round_price(stop_price, filters.get("tick_size", 0.01))
        qty_rounded  = self._round_quantity(qty, filters["step_size"])

        try:
            if market == "futures":
                self._client.futures_create_order(
                    symbol=symbol, side="SELL", type="STOP_MARKET",
                    quantity=qty_rounded, stopPrice=rounded_stop,
                    reduceOnly=True, workingType="MARK_PRICE",
                    newClientOrderId=stop_coid,
                )
            else:
                self._client.create_order(
                    symbol=symbol, side=Client.SIDE_SELL,
                    type=Client.ORDER_TYPE_STOP_LOSS,
                    quantity=qty_rounded, stopPrice=rounded_stop,
                    newClientOrderId=stop_coid,
                )
            logger.info(
                f"[EXCHANGE STOP] {symbol} {market} stop={rounded_stop:.6f} "
                f"qty={qty_rounded:.6f} id={stop_coid}"
            )
            return stop_coid

        except BinanceAPIException as e:
            logger.error(f"[EXCHANGE STOP] {symbol} failed: {e.status_code} {e.message}")
            return None
        except Exception as e:
            logger.error(f"[EXCHANGE STOP] {symbol} unexpected error: {e}")
            return None

    def _cancel_exchange_stop(self, symbol: str, stop_coid: str, market: str = "spot"):
        """Cancel a resting stop order. Idempotent — ignores 'order not found' (-2011)."""
        try:
            if market == "futures":
                self._client.futures_cancel_order(symbol=symbol, origClientOrderId=stop_coid)
            else:
                self._client.cancel_order(symbol=symbol, origClientOrderId=stop_coid)
            logger.info(f"[CANCEL STOP] {symbol} {market} {stop_coid}")

        except BinanceAPIException as e:
            if e.code == -2011:
                # Stop already filled or cancelled — the stop-loss may have fired
                # while the bot was down. Log clearly; engine should reconcile.
                logger.warning(
                    f"[CANCEL STOP] {symbol} stop {stop_coid} not found (code -2011) — "
                    "it may have already been triggered. Verify position on Binance."
                )
            else:
                logger.error(f"[CANCEL STOP] {symbol} cancel error: {e.status_code} {e.message}")
        except Exception as e:
            logger.error(f"[CANCEL STOP] {symbol} unexpected error: {e}")

    # ── Futures account setup ─────────────────────────────────────────────────

    def _ensure_futures_setup(self, symbol: str):
        """Set isolated margin and configured leverage for a futures symbol (once per session)."""
        if symbol in self._futures_setup_done:
            return
        try:
            self._client.futures_change_margin_type(
                symbol=symbol, marginType=Config.FUTURES_MARGIN_TYPE
            )
        except BinanceAPIException as e:
            # "No need to change margin type" is expected if already set
            if "No need to change" not in (e.message or ""):
                logger.warning(f"[{symbol}] Could not set margin type: {e.message}")
        try:
            self._client.futures_change_leverage(
                symbol=symbol, leverage=Config.FUTURES_LEVERAGE
            )
            logger.info(
                f"[{symbol}] Futures setup: {Config.FUTURES_MARGIN_TYPE} margin, "
                f"{Config.FUTURES_LEVERAGE}x leverage"
            )
        except BinanceAPIException as e:
            logger.warning(f"[{symbol}] Could not set leverage: {e.message}")
        self._futures_setup_done.add(symbol)

    # ── Paper execution ───────────────────────────────────────────────────────

    def _paper_fill(self, symbol: str, side: str, quantity: float,
                    price: float, market: str = "spot") -> OrderResult:
        fee = price * quantity * BINANCE_FEE
        logger.info(
            f"[PAPER {side}] {symbol} qty={quantity:.6f} price={price:.4f} "
            f"fee=${fee:.4f} market={market}"
        )
        return OrderResult(
            symbol=symbol, side=side, quantity=quantity, price=price,
            fee_usdt=fee, order_id=None, is_paper=True,
            timestamp=datetime.now(timezone.utc), market=market,
        )

    # ── Filter helpers ────────────────────────────────────────────────────────

    def _get_filters(self, symbol: str, market: str = "spot") -> dict:
        cache_key = f"{market}:{symbol}"
        if cache_key in self._filters:
            return self._filters[cache_key]

        try:
            if market == "futures":
                info = self._client.futures_exchange_info()
            else:
                info = self._client.get_exchange_info()

            for s in info["symbols"]:
                f_map = {f["filterType"]: f for f in s["filters"]}
                key = f"{market}:{s['symbol']}"
                notional_filter = f_map.get("MIN_NOTIONAL") or f_map.get("NOTIONAL") or {}
                self._filters[key] = {
                    "step_size":    float(f_map.get("LOT_SIZE",     {}).get("stepSize",    "0.00001")),
                    "tick_size":    float(f_map.get("PRICE_FILTER", {}).get("tickSize",    "0.01")),
                    "min_notional": float(notional_filter.get("minNotional", "10")),
                }
        except Exception as e:
            logger.warning(f"Could not load {market} exchange filters: {e}")
            self._filters[cache_key] = {"step_size": 0.00001, "tick_size": 0.01, "min_notional": 10.0}

        return self._filters.get(cache_key, {"step_size": 0.00001, "tick_size": 0.01, "min_notional": 10.0})

    @staticmethod
    def _round_quantity(qty: float, step: float) -> float:
        """Round down quantity to the nearest valid lot size step."""
        if step <= 0:
            return round(qty, 6)
        precision = int(round(-math.log10(step)))
        factor = 10 ** precision
        return math.floor(qty * factor) / factor

    @staticmethod
    def _round_price(price: float, tick: float) -> float:
        """Round down a stop price to the nearest tick (conservative — never past the stop)."""
        if tick <= 0:
            return round(price, 8)
        precision = max(0, int(round(-math.log10(tick))))
        factor = 10 ** precision
        return math.floor(price * factor) / factor
