"""
GaryEdge v3 — Multi-Timeframe Momentum with Partial Exits
==========================================================

Philosophy
----------
Trade WITH the 1h trend. No counter-trend longs.
Enter only when multiple independent factors converge on a high-conviction
5m setup. Lock in 60 % of the profit at TP1 and let the remainder ride
to TP2 with a breakeven stop — ensuring every winner that reaches the
first target cannot become a loser.

Why this beats v2
-----------------
• 1h EMA gate eliminates the majority of counter-trend fakeouts.
• Taker-buy ratio distinguishes real buying pressure from wash volume.
• Stochastic RSI pinpoints fresh momentum crosses, avoiding late entries.
• Upper-wick filter rejects candles where sellers immediately pushed back.
• Wider SL (1.5× ATR) reduces stop-hunting; TP1/TP2 structure gives 2.5–3:1 R/R.
• Breakeven stop after TP1: winning trades can no longer become losers.

Scoring (0-100 points)
-----------------------
1. Multi-TF EMA       0-25  5m stack quality, 1h must be bullish (gate)
2. Volume quality     0-20  Surge size + taker-buy buyer dominance
3. RSI + Stoch RSI    0-20  Momentum zone + fresh K/D cross
4. MACD               0-15  Histogram direction + zero-cross bonus
5. Candle pattern     0-15  Bullish body + absence of rejection wick
6. Breakout / early   0-5   New high breakout or early momentum on volume

Gate      : 1h EMA9 ≤ EMA21 → return None (no longs against 1h trend)
ATR gate  : skip if ATR < 0.25 % (dead) or > 3.0 % (too wild)
Threshold : 62 / 100  (raised by regime bumps in config for ranging/bear)
SL        : 1.5× ATR  (min 0.8 %, max 2.0 %)
TP1       : 2.5× ATR  (min 1.5 %, max 3.5 %) — 60 % exit, SL → breakeven
TP2       : 4.5× ATR  (min 3.0 %, max 7.0 %) — remaining 40 % exit
Time stop : 3 h
"""

import logging
from dataclasses import dataclass, field
from typing import Optional, Callable

from config import Config

logger = logging.getLogger("garypto.strategy")


@dataclass
class Signal:
    symbol: str
    score: int
    entry_price: float
    stop_loss: float
    take_profit: float     # TP2 — final 40 % exit target
    tp1: float = 0.0      # TP1 — first 60 % partial-exit target
    reasoning: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "symbol":      self.symbol,
            "score":       self.score,
            "entry_price": self.entry_price,
            "stop_loss":   round(self.stop_loss,   8),
            "take_profit": round(self.take_profit,  8),
            "tp1":         round(self.tp1,          8),
            "reasoning":   self.reasoning,
        }


class GaryMomentum:
    """
    Stateless scorer — call analyze() for each symbol every cycle.
    Pass an optional `thinking_cb` callback to receive real-time
    reasoning events streamed to the dashboard.
    """

    NAME    = "GaryEdge"
    VERSION = "3.0"

    STRATEGY_DESCRIPTION = (
        "GaryEdge v3: 1h EMA trend gate + 6-factor 5m scoring. "
        "No counter-trend longs. Threshold 62/100. "
        "SL 1.5× ATR | TP1 2.5× ATR (60% exit → SL to breakeven) | "
        "TP2 4.5× ATR (remaining 40%). Time stop 3 h."
    )

    # ATR gate bounds
    _ATR_MIN = 0.25   # % — skip dead markets
    _ATR_MAX = 3.00   # % — skip excessively wild coins

    # SL / TP multipliers of ATR
    _SL_ATR  = 1.5
    _TP1_ATR = 2.5
    _TP2_ATR = 4.5

    # Hard bounds (%)
    _SL_MIN  = 0.008   # 0.8 %
    _SL_MAX  = 0.020   # 2.0 %
    _TP1_MIN = 0.015   # 1.5 %
    _TP1_MAX = 0.035   # 3.5 %
    _TP2_MIN = 0.030   # 3.0 %
    _TP2_MAX = 0.070   # 7.0 %

    def analyze(
        self,
        symbol: str,
        data: dict,
        thinking_cb: Optional[Callable] = None,
    ) -> Optional[Signal]:

        def emit(step: str, detail: str, pts: int, total: int):
            if thinking_cb:
                thinking_cb({"symbol": symbol, "step": step,
                              "detail": detail, "pts": pts, "total": total})

        score = 0
        reasoning = []

        # ── ATR gate ──────────────────────────────────────────────────────────
        atr_pct = data.get("atr_pct", 1.0)
        if atr_pct < self._ATR_MIN:
            detail = f"ATR {atr_pct:.2f}% < {self._ATR_MIN}% — market too quiet, skipping"
            emit("atr_gate", detail, 0, 0)
            return None
        if atr_pct > self._ATR_MAX:
            detail = f"ATR {atr_pct:.2f}% > {self._ATR_MAX}% — market too wild, skipping"
            emit("atr_gate", detail, 0, 0)
            return None

        # ── 1h trend gate — NO counter-trend longs ────────────────────────────
        ema9_1h  = data.get("ema9_1h",  0.0)
        ema21_1h = data.get("ema21_1h", 0.0)
        if ema9_1h <= ema21_1h:
            detail = (
                f"1h EMA9 {ema9_1h:.6f} ≤ EMA21 {ema21_1h:.6f} — "
                f"bearish on higher timeframe, no long"
            )
            emit("trend_gate", detail, 0, 0)
            return None

        # ── Factor 1: Multi-TF EMA alignment (0-25) ──────────────────────────
        ema9  = data.get("ema9",  0.0)
        ema21 = data.get("ema21", 0.0)
        ema50 = data.get("ema50", 0.0)

        if ema9 > ema21 > ema50:
            pts  = 25
            desc = "5m EMA9 > EMA21 > EMA50 + 1h bullish — full trend alignment"
        elif ema9 > ema21:
            pts  = 15
            desc = "5m EMA9 > EMA21 + 1h bullish — short-term trend aligned"
        elif ema9 > ema50:
            pts  = 8
            desc = "5m EMA9 > EMA50 + 1h bullish — above long-term MA only"
        else:
            pts  = 3
            desc = "5m EMAs mixed — 1h bullish but local trend weak"

        score += pts
        line = f"{desc} → +{pts} pts"
        reasoning.append(line)
        emit("ema", line, pts, score)

        # ── Factor 2: Volume quality (0-20) ──────────────────────────────────
        vol_ratio       = data.get("vol_ratio",       0.0)
        taker_buy_ratio = data.get("taker_buy_ratio", 0.5)

        if vol_ratio >= 3.0 and taker_buy_ratio >= 0.60:
            pts  = 20
            desc = (f"Vol {vol_ratio:.1f}× + {taker_buy_ratio:.0%} taker buy "
                    f"— buyers dominating surge")
        elif vol_ratio >= 2.0 and taker_buy_ratio >= 0.55:
            pts  = 15
            desc = (f"Vol {vol_ratio:.1f}× + {taker_buy_ratio:.0%} taker buy "
                    f"— solid buy pressure")
        elif vol_ratio >= 2.0:
            pts  = 10
            desc = f"Vol {vol_ratio:.1f}× avg — volume up, buyer ratio neutral"
        elif vol_ratio >= 1.5 and taker_buy_ratio >= 0.55:
            pts  = 8
            desc = (f"Vol {vol_ratio:.1f}× + {taker_buy_ratio:.0%} taker buy "
                    f"— moderate buy interest")
        elif vol_ratio >= 1.5:
            pts  = 5
            desc = f"Vol {vol_ratio:.1f}× avg — modest volume build"
        else:
            pts  = 0
            desc = f"Vol {vol_ratio:.1f}× — insufficient volume"

        score += pts
        line = f"{desc} → +{pts} pts"
        reasoning.append(line)
        emit("volume", line, pts, score)

        # ── Factor 3: RSI + Stochastic RSI (0-20) ────────────────────────────
        rsi     = data.get("rsi",     50.0)
        stoch_k = data.get("stoch_k", 50.0)
        stoch_d = data.get("stoch_d", 50.0)

        if 48 <= rsi < 63 and stoch_k > stoch_d and stoch_k < 72:
            pts  = 20
            desc = (f"RSI {rsi:.1f} + StochK {stoch_k:.0f}>{stoch_d:.0f} "
                    f"— perfect momentum zone, fresh cross")
        elif 48 <= rsi < 67 and stoch_k > stoch_d:
            pts  = 14
            desc = f"RSI {rsi:.1f} + StochK {stoch_k:.0f}>{stoch_d:.0f} — momentum aligned"
        elif 50 <= rsi < 68:
            pts  = 8
            desc = f"RSI {rsi:.1f} — in momentum zone"
        elif 68 <= rsi < 74:
            pts  = 4
            desc = f"RSI {rsi:.1f} — approaching overbought, caution"
        else:
            pts  = 0
            desc = (f"RSI {rsi:.1f} — overbought" if rsi >= 74
                    else f"RSI {rsi:.1f} — too weak / bearish")

        score += pts
        line = f"{desc} → +{pts} pts"
        reasoning.append(line)
        emit("rsi", line, pts, score)

        # ── Factor 4: MACD quality (0-15) ────────────────────────────────────
        hist      = data.get("macd_hist",      0.0)
        hist_prev = data.get("macd_hist_prev", 0.0)

        if hist > 0 and hist_prev <= 0:
            pts  = 15
            desc = "MACD histogram fresh zero-cross ↑ — new momentum impulse"
        elif hist > 0 and hist > hist_prev:
            pts  = 10
            desc = "MACD histogram positive & accelerating"
        elif hist > 0:
            pts  = 5
            desc = "MACD histogram positive (momentum slowing)"
        else:
            pts  = 0
            desc = "MACD histogram negative"

        score += pts
        line = f"{desc} → +{pts} pts"
        reasoning.append(line)
        emit("macd", line, pts, score)

        # ── Factor 5: Candle pattern quality (0-15) ───────────────────────────
        body_pct       = data.get("candle_body_pct", 0.0)
        upper_wick_pct = data.get("upper_wick_pct",  0.0)

        if body_pct >= 60 and upper_wick_pct < 20:
            pts  = 15
            desc = (f"Strong bullish candle: {body_pct:.0f}% body, "
                    f"{upper_wick_pct:.0f}% upper wick — no rejection")
        elif body_pct >= 40 and upper_wick_pct < 35:
            pts  = 10
            desc = f"Solid bullish candle: {body_pct:.0f}% body"
        elif body_pct >= 20:
            pts  = 5
            desc = f"Weak bullish body: {body_pct:.0f}%"
        else:
            pts  = 0
            if body_pct <= 0:
                desc = "Bearish / doji candle — no directional confirmation"
            else:
                desc = f"Tiny body {body_pct:.0f}%"
            if upper_wick_pct > 50:
                desc += f" + heavy rejection wick {upper_wick_pct:.0f}%"

        score += pts
        line = f"{desc} → +{pts} pts"
        reasoning.append(line)
        emit("candle", line, pts, score)

        # ── Factor 6: Breakout / early momentum (0-5) ────────────────────────
        price   = data.get("price",            0.0)
        high_20 = data.get("high_20",          price)
        chg     = data.get("price_change_pct", 0.0)
        breaking_high = price > high_20 > 0

        if breaking_high and vol_ratio >= 2.0:
            pts  = 5
            desc = (f"Breaking 20-period high ${high_20:.4f} "
                    f"with {vol_ratio:.1f}× volume — confirmed breakout")
        elif 0.10 <= chg < 0.80 and vol_ratio >= 1.5:
            pts  = 3
            desc = f"Early move +{chg:.2f}% on {vol_ratio:.1f}× volume — ideal entry timing"
        elif 0.05 <= chg < 1.20:
            pts  = 1
            desc = f"Small upward candle +{chg:.2f}%"
        else:
            pts  = 0
            desc = (f"FOMO: +{chg:.2f}% already moved" if chg >= 1.20
                    else f"No meaningful momentum ({chg:.2f}%)")

        score += pts
        line = f"{desc} → +{pts} pts"
        reasoning.append(line)
        emit("breakout", line, pts, score)

        # ── Decision ──────────────────────────────────────────────────────────
        threshold = Config.ENTRY_THRESHOLD

        if thinking_cb:
            thinking_cb({
                "symbol": symbol,
                "step":   "decision",
                "detail": (
                    f"Score {score}/100 — threshold {threshold} — "
                    f"{'✅ SIGNAL' if score >= threshold else '❌ NO SIGNAL'}"
                ),
                "pts":   0,
                "total": score,
            })

        if score < threshold or price <= 0:
            return None

        # ── ATR-based SL / TP1 / TP2 ─────────────────────────────────────────
        sl_pct  = max(self._SL_MIN,  min(self._SL_MAX,  self._SL_ATR  * atr_pct / 100))
        tp1_pct = max(self._TP1_MIN, min(self._TP1_MAX, self._TP1_ATR * atr_pct / 100))
        tp2_pct = max(self._TP2_MIN, min(self._TP2_MAX, self._TP2_ATR * atr_pct / 100))

        # ── Fee-aware filter ──────────────────────────────────────────────────
        # Use the raw (pre-floor) TP1 to detect genuinely quiet markets where
        # the fee floor would lift TP1 artificially high relative to volatility.
        raw_tp1_pct = self._TP1_ATR * atr_pct / 100
        min_move_pct = Config.FEE_FILTER_MULTIPLIER * Config.round_trip_fee()
        if raw_tp1_pct < min_move_pct:
            detail = (
                f"Fee filter: raw TP1 {raw_tp1_pct*100:.3f}% < "
                f"{min_move_pct*100:.2f}% ({Config.FEE_FILTER_MULTIPLIER:.0f}× "
                f"round-trip fee) — not fee-viable at current volatility"
            )
            emit("fee_filter", detail, 0, score)
            return None

        sl  = price * (1 - sl_pct)
        tp1 = price * (1 + tp1_pct)
        tp2 = price * (1 + tp2_pct)

        logger.info(
            f"[{symbol}] SIGNAL  score={score}  "
            f"entry={price:.4f}  "
            f"SL={sl:.4f} (-{sl_pct*100:.2f}%)  "
            f"TP1={tp1:.4f} (+{tp1_pct*100:.2f}%)  "
            f"TP2={tp2:.4f} (+{tp2_pct*100:.2f}%)  "
            f"ATR={atr_pct:.2f}%"
        )

        return Signal(
            symbol=symbol,
            score=score,
            entry_price=price,
            stop_loss=sl,
            take_profit=tp2,
            tp1=tp1,
            reasoning=reasoning,
        )
