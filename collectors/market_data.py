"""
Market data collector — fetches OHLCV candles from Binance and computes
all indicators needed by GaryEdge v3.
Uses the synchronous python-binance Client (runs in a thread pool).
"""

import logging
import math
import threading
from typing import Optional
from datetime import datetime, timezone

import pandas as pd
from binance.client import Client
from binance.exceptions import BinanceAPIException

from config import Config

logger = logging.getLogger("garypto.collector")

_KLINE_COLS = [
    "open_time", "open", "high", "low", "close", "volume",
    "close_time", "quote_asset_volume", "num_trades",
    "taker_buy_base", "taker_buy_quote", "ignore",
]


class MarketDataCollector:
    """
    Fetches market data from Binance and computes technical indicators.
    Thread-safe: each call is stateless except for weight tracking.
    """

    def __init__(self, client: Client):
        self._client = client
        self._exchange_info: dict = {}
        self._api_weight: int = 0
        self._weight_lock = threading.Lock()
        self._attach_weight_hook(client)

    # ── API weight tracking ───────────────────────────────────────────────────

    def _attach_weight_hook(self, client: Client):
        """Inject a response hook into the Binance client session to track API weight."""
        try:
            client.session.hooks["response"].append(self._on_response)
        except Exception as e:
            logger.debug(f"Could not attach weight hook: {e}")

    def _on_response(self, response, *args, **kwargs):
        """Called for every HTTP response from the Binance client session."""
        try:
            raw = response.headers.get("X-MBX-USED-WEIGHT-1M")
            if raw is not None:
                weight = int(raw)
                with self._weight_lock:
                    self._api_weight = weight
                warn_threshold = int(Config.API_WEIGHT_LIMIT * Config.API_WEIGHT_WARN_PCT)
                if weight >= warn_threshold:
                    logger.warning(
                        f"API weight {weight}/{Config.API_WEIGHT_LIMIT} "
                        f"— {weight / Config.API_WEIGHT_LIMIT:.0%} of limit"
                    )
        except Exception:
            pass

    @property
    def api_weight(self) -> int:
        """Current 1-minute API weight usage (thread-safe read)."""
        with self._weight_lock:
            return self._api_weight

    # ── Public API ────────────────────────────────────────────────────────────

    def get_market_data(self, symbol: str) -> Optional[dict]:
        """
        Return all market data + indicators for one symbol.
        Fetches both 5m (entry signals) and 1h (trend gate) klines.
        Returns None if the symbol is unavailable or data is insufficient.
        """
        try:
            klines = self._client.get_klines(
                symbol=symbol,
                interval=Config.KLINE_INTERVAL,
                limit=Config.KLINE_LIMIT,
            )
            if len(klines) < 60:
                return None

            df = self._to_dataframe(klines)
            indicators = self._calculate_indicators(df)
            if indicators is None:
                return None

            # 1h multi-timeframe trend (gate: no longs when 1h is bearish)
            try:
                klines_1h = self._client.get_klines(symbol=symbol, interval="1h", limit=30)
                if len(klines_1h) >= 20:
                    df_1h = self._to_dataframe(klines_1h)
                    indicators.update(self._calculate_1h_trend(df_1h))
                else:
                    raise ValueError("insufficient 1h candles")
            except Exception:
                # Neutral fallback: treat as slightly bullish so ATR gate still works
                ema9 = indicators.get("ema9", 1.0)
                indicators.setdefault("ema9_1h",  ema9 * 1.001)
                indicators.setdefault("ema21_1h", ema9)

            return {
                "symbol": symbol,
                "price": float(df["close"].iloc[-1]),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                **indicators,
            }

        except BinanceAPIException as e:
            logger.warning(f"Binance API error for {symbol}: {e}")
            return None
        except Exception as e:
            logger.warning(f"Failed to get data for {symbol}: {e}")
            return None

    def get_price(self, symbol: str) -> Optional[float]:
        """Lightweight price fetch — used for SL/TP monitoring."""
        try:
            ticker = self._client.get_symbol_ticker(symbol=symbol)
            return float(ticker["price"])
        except Exception as e:
            logger.warning(f"Price fetch failed for {symbol}: {e}")
            return None

    def get_usdt_balance(self) -> float:
        """Return free USDT balance on the account."""
        try:
            account = self._client.get_account()
            for b in account["balances"]:
                if b["asset"] == "USDT":
                    return float(b["free"])
        except Exception as e:
            logger.error(f"Failed to get USDT balance: {e}")
        return 0.0

    def get_all_balances(self) -> dict:
        """Return {asset: free_amount} for all non-zero balances."""
        try:
            account = self._client.get_account()
            return {
                b["asset"]: float(b["free"])
                for b in account["balances"]
                if float(b["free"]) > 0
            }
        except Exception as e:
            logger.error(f"Failed to get balances: {e}")
            return {}

    def get_btc_regime(self) -> dict:
        """
        Fetch BTC 1h klines and return the current macro regime.
        Returns: {"trend": "bull"|"bear"|"ranging"|"unknown", "adx": float, "ema_bullish": bool}
        """
        try:
            klines = self._client.get_klines(symbol="BTCUSDT", interval="1h", limit=60)
            if len(klines) < 30:
                return {"trend": "unknown", "adx": 0.0, "ema_bullish": True}
            df = self._to_dataframe(klines)
            close = df["close"]
            ema9  = float(close.ewm(span=9,  adjust=False).mean().iloc[-1])
            ema21 = float(close.ewm(span=21, adjust=False).mean().iloc[-1])
            adx   = _adx(df)
            ema_bull = ema9 > ema21
            if adx < 20:
                trend = "ranging"
            elif ema_bull:
                trend = "bull"
            else:
                trend = "bear"
            return {"trend": trend, "adx": round(adx, 1), "ema_bullish": ema_bull}
        except Exception as e:
            logger.warning(f"BTC regime fetch failed: {e}")
            return {"trend": "unknown", "adx": 0.0, "ema_bullish": True}

    def get_symbol_filters(self, symbol: str) -> dict:
        """Return lot-size step and min notional for a symbol (cached)."""
        if symbol in self._exchange_info:
            return self._exchange_info[symbol]

        try:
            info = self._client.get_exchange_info()
            for s in info["symbols"]:
                filters = {f["filterType"]: f for f in s["filters"]}
                step_size    = float(filters.get("LOT_SIZE",    {}).get("stepSize",    "0.00001"))
                min_notional = float(filters.get("MIN_NOTIONAL",{}).get("minNotional", "10"))
                self._exchange_info[s["symbol"]] = {
                    "step_size": step_size,
                    "min_notional": min_notional,
                }
        except Exception as e:
            logger.warning(f"Exchange info fetch failed: {e}")
            return {"step_size": 0.00001, "min_notional": 10.0}

        return self._exchange_info.get(symbol, {"step_size": 0.00001, "min_notional": 10.0})

    # ── Private helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _to_dataframe(klines: list) -> pd.DataFrame:
        df = pd.DataFrame(klines, columns=_KLINE_COLS)
        for col in ["open", "high", "low", "close", "volume",
                    "quote_asset_volume", "taker_buy_quote"]:
            df[col] = df[col].astype(float)
        df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
        return df

    @staticmethod
    def _calculate_1h_trend(df: pd.DataFrame) -> dict:
        """Compute EMA9 and EMA21 on the 1h timeframe for trend gating."""
        close = df["close"]
        ema9  = float(close.ewm(span=9,  adjust=False).mean().iloc[-1])
        ema21 = float(close.ewm(span=21, adjust=False).mean().iloc[-1])
        return {"ema9_1h": ema9, "ema21_1h": ema21}

    @staticmethod
    def _calculate_indicators(df: pd.DataFrame) -> Optional[dict]:
        """
        Compute all indicators required by GaryEdge v3.
        Returns None if any critical indicator is NaN.
        """
        close  = df["close"]
        volume = df["volume"]
        high   = df["high"]
        low    = df["low"]

        # ── EMAs ──────────────────────────────────────────────────────────────
        ema9  = close.ewm(span=9,  adjust=False).mean()
        ema21 = close.ewm(span=21, adjust=False).mean()
        ema50 = close.ewm(span=50, adjust=False).mean()

        # ── RSI (14) ──────────────────────────────────────────────────────────
        delta = close.diff()
        gain  = delta.clip(lower=0).rolling(14).mean()
        loss  = (-delta.clip(upper=0)).rolling(14).mean()
        rs    = gain / loss.replace(0, 1e-9)
        rsi   = 100 - (100 / (1 + rs))

        # ── Stochastic RSI (14, 3, 3) ─────────────────────────────────────────
        rsi_min   = rsi.rolling(14).min()
        rsi_max   = rsi.rolling(14).max()
        stoch_rsi = (rsi - rsi_min) / (rsi_max - rsi_min).replace(0, 1e-9) * 100
        stoch_k   = stoch_rsi.rolling(3).mean()
        stoch_d   = stoch_k.rolling(3).mean()

        # ── MACD (12, 26, 9) ─────────────────────────────────────────────────
        ema12     = close.ewm(span=12, adjust=False).mean()
        ema26     = close.ewm(span=26, adjust=False).mean()
        macd_line = ema12 - ema26
        sig_line  = macd_line.ewm(span=9, adjust=False).mean()
        macd_hist = macd_line - sig_line

        # ── Volume ratio (current vs 20-period rolling mean) ──────────────────
        vol_ma    = volume.rolling(20).mean()
        vol_ratio = volume / vol_ma.replace(0, 1e-9)

        # ── Taker-buy pressure: fraction of volume initiated by buyers ────────
        taker_buy_ratio = (
            df["taker_buy_quote"] / df["quote_asset_volume"].replace(0, 1e-9)
        )

        # ── Price momentum: % change of last completed candle ─────────────────
        price_change_pct = ((close.iloc[-1] - close.iloc[-2]) / close.iloc[-2]) * 100

        # ── Candle quality ────────────────────────────────────────────────────
        last_open  = float(df["open"].iloc[-1])
        last_close = float(close.iloc[-1])
        last_high  = float(high.iloc[-1])
        last_low   = float(low.iloc[-1])
        candle_range    = last_high - last_low
        candle_body_pct = ((last_close - last_open) / candle_range * 100
                           if candle_range > 0 else 0.0)
        upper_wick      = last_high - max(last_open, last_close)
        upper_wick_pct  = (upper_wick / candle_range * 100 if candle_range > 0 else 0.0)

        # ── 20-period high for breakout detection (excludes current candle) ───
        high_20 = float(high.iloc[-21:-1].max()) if len(high) > 21 else float(high.max())

        last = {
            "ema9":             float(ema9.iloc[-1]),
            "ema21":            float(ema21.iloc[-1]),
            "ema50":            float(ema50.iloc[-1]),
            "rsi":              float(rsi.iloc[-1]),
            "stoch_k":          float(stoch_k.iloc[-1]),
            "stoch_d":          float(stoch_d.iloc[-1]),
            "macd_hist":        float(macd_hist.iloc[-1]),
            "macd_hist_prev":   float(macd_hist.iloc[-2]),
            "vol_ratio":        float(vol_ratio.iloc[-1]),
            "taker_buy_ratio":  float(taker_buy_ratio.iloc[-1]),
            "price_change_pct": float(price_change_pct),
            "atr_pct":          _atr_pct(df),
            "candle_body_pct":  candle_body_pct,
            "upper_wick_pct":   upper_wick_pct,
            "high_20":          high_20,
        }

        if any(math.isnan(v) for v in last.values() if isinstance(v, float)):
            return None

        return last


def _adx(df: pd.DataFrame, period: int = 14) -> float:
    """Average Directional Index — measures trend strength (0-100)."""
    high  = df["high"]
    low   = df["low"]
    close = df["close"]
    prev_close = close.shift(1)

    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low  - prev_close).abs(),
    ], axis=1).max(axis=1)

    up   = high.diff()
    down = -low.diff()
    plus_dm  = up.where((up > down)   & (up > 0),   0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)

    atr      = tr.ewm(span=period, adjust=False).mean()
    plus_di  = 100 * plus_dm.ewm(span=period, adjust=False).mean() / atr.replace(0, 1e-9)
    minus_di = 100 * minus_dm.ewm(span=period, adjust=False).mean() / atr.replace(0, 1e-9)
    dx       = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-9)
    return float(dx.ewm(span=period, adjust=False).mean().iloc[-1])


def _atr_pct(df: pd.DataFrame, period: int = 14) -> float:
    """Average True Range as % of current price (for volatility context)."""
    high = df["high"]
    low  = df["low"]
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low  - prev_close).abs(),
    ], axis=1).max(axis=1)
    atr   = tr.rolling(period).mean().iloc[-1]
    price = df["close"].iloc[-1]
    return (atr / price) * 100 if price > 0 else 0.0
