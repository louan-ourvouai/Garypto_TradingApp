# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the Bot

```bash
# Setup (first time)
pip install -r requirements.txt
cp .env.example .env        # then fill in your Binance API keys

# Run (paper mode by default, port 5000)
python main.py

# Live trading mode (real Binance orders)
python main.py --live

# Disable auto-trading on start (dashboard only, toggle from UI)
python main.py --no-trade

# Custom port
python main.py --port 8080
```

Open `http://localhost:5000` in your browser. Use the dashboard buttons to Start/Stop trading and switch Paper/Live.

## Architecture

### Core Loop (`core/engine.py` — `Engine.run()` → `_run_cycle()`)

Single thread, runs every 30 seconds:
1. **Fetch** — All pairs in parallel via `ThreadPoolExecutor` (10 workers, 25s timeout). Each symbol fetches **both 5m and 1h klines**.
2. **Check stops** — Scan open positions for: partial exit at TP1 (60% close, SL→breakeven), trailing stop update, SL / TP2 / time-stop full exit
3. **Analyse** — `GaryMomentum.analyze()` scores every pair 0–100, streams real-time thinking events via SocketIO
4. **Risk gate** — `RiskManager.can_trade()` checks kill switch, daily loss, cooldowns, position limits
5. **Execute** — `OrderExecutor.buy()` → real Binance market order (live) or simulated fill (paper)
6. **Snapshot** — Save P&L snapshot every 10 cycles to SQLite
7. **Emit** — `socketio.emit('portfolio_update', ...)` to update all connected browsers

### Strategy: GaryEdge v3 (`strategies/gary_momentum.py`)

6-factor scoring with a mandatory 1h EMA trend gate. Entry when score ≥ 62/100.

**1h Trend Gate (hard block):** if `1h EMA9 ≤ 1h EMA21` → return None. No counter-trend longs.

| Factor | Max | Logic |
|--------|-----|-------|
| Multi-TF EMA | 25 | 5m EMA9>EMA21>EMA50 + 1h bullish → 25pts |
| Volume quality | 20 | vol_ratio + taker_buy_ratio ≥ 0.60 → 20pts |
| RSI + Stoch RSI | 20 | RSI 48-63 + StochK>StochD < 72 → 20pts |
| MACD | 15 | fresh zero-cross → 15pts; positive+accel → 10pts |
| Candle pattern | 15 | body ≥ 60% + upper wick < 20% → 15pts |
| Breakout/early | 5 | breaking 20-period high with 2x vol → 5pts |

**ATR gate:** skip if ATR < 0.25% (dead) or > 3.0% (too wild).

**Exit structure (TP1 + TP2):**
- SL = 1.5× ATR (min 0.8%, max 2.0%)
- TP1 = 2.5× ATR (min 1.5%, max 3.5%) → close **60%** of position, move SL to breakeven
- TP2 = 4.5× ATR (min 3.0%, max 7.0%) → close remaining **40%**
- Time-stop: 3h
- Effective R/R ≈ 3:1 to TP2; after TP1 hit, remaining 40% cannot lose money

**Regime thresholds** (bumped on top of base 62):
- Bull (ADX ≥ 20): 62 / Ranging: 70 / Bear: 77 / Unknown: 67

### Data Flow
```
BinanceCollector.get_market_data(symbol)     → 5m klines + 1h klines → pandas indicators
GaryMomentum.analyze(symbol, data, cb)       → Signal(score, sl, tp1, tp2, reasoning)
RiskManager.can_trade(symbol, stats)         → (bool, reason)
OrderExecutor.buy(symbol, usdt, price)       → OrderResult (paper or live)
Portfolio.open_position(..., tp1=...)        → persisted to JSON + SQLite
Engine._check_stops()                        → partial exit at TP1 / full exit at TP2 or SL
Engine._emit('portfolio_update', ...)        → SocketIO → browser
```

### Partial Exit Flow (TP1)
When price >= `pos.tp1` and `pos.partially_closed is False`:
1. `OrderExecutor.sell(symbol, qty * 0.60, price)` — sell 60%
2. `Portfolio.partial_close_position(...)` — returns proceeds, sets `pos.stop_loss = pos.entry_price`, marks `pos.partially_closed = True`
3. Telegram notification sent with P&L on partial
4. `continue` — remaining 40% stays open, monitored for TP2 or trailing stop

### Live Mode — Currency Consolidation
`Engine.consolidate_to_usdt()` iterates all non-USDT balances, sells any with value ≥ $11 via `OrderExecutor.sell()`, then resets the portfolio with the total USDT balance. Triggered from dashboard button.

### Risk Management (two-layer)
- **`core/risk_manager.py`** — per-cycle: kill switch at −20% drawdown, daily loss pause at −10%, per-symbol cooldown (30min), post-stop-loss cooldown (60min), max 4 simultaneous positions
- **`core/portfolio.py`** — persists capital/positions to `data/portfolio_{mode}.json` + trades to SQLite. `Position` dataclass includes `tp1`, `partially_closed`, `max_price` fields.

### Dashboard (`web/dashboard.py` + `web/templates/index.html`)
Flask + Flask-SocketIO on port 5000. Engine singleton is imported by both `dashboard.py` and `main.py`. SocketIO instance is wired into the engine via `engine.set_socketio(socketio)` after Flask init. Frontend: inline Vue-style JS (no build step), Chart.js for P&L curve, Tailwind CSS CDN, EN/FR i18n toggle.

### Module-level engine singleton
```python
# core/engine.py
engine = Engine()   # imported by dashboard.py and main.py
```
This single instance is shared between the background engine thread and the Flask request threads. SocketIO `emit()` is thread-safe.

## Key Conventions

- Indicators calculated from raw klines using pandas (no `ta` library) — in `collectors/market_data.py`
- **Two kline fetches per symbol per cycle**: 5m (100 candles, `Config.KLINE_INTERVAL`) + 1h (30 candles, hardcoded) for the trend gate
- New indicators added in v3: `taker_buy_ratio` (from `taker_buy_quote / quote_asset_volume`), `stoch_k`/`stoch_d` (Stochastic RSI 14,3,3), `upper_wick_pct`, `high_20` (20-period rolling high), `ema9_1h`/`ema21_1h`
- Paper mode fills at current market price with `BINANCE_FEE = 0.001` deducted
- Lot size rounding: `math.floor(qty * 10^precision) / 10^precision` (always round down, never up)
- `TESTNET_CAPITAL` env var sets paper starting capital; in live mode the real USDT balance is used
- State files: `data/portfolio_paper.json`, `data/portfolio_live.json`, `data/risk_state.json`
- Database: `data/garypto.db` (SQLite) — tables: `trades`, `pnl_snapshots`
- Trading sessions: 8–22 UTC (London + US sessions) — no trading in dead overnight hours

## Strategy Tuning Quick Reference

All tunable parameters are in `config.py`:

| Parameter | Value | Effect |
|-----------|-------|--------|
| `ENTRY_THRESHOLD` | 62 | Minimum score to open a trade |
| `TIME_STOP_HOURS` | 3.0 | Force-close after N hours |
| `TRADE_SESSIONS` | [(8, 22)] | UTC hours allowed for new entries |
| `PARTIAL_EXIT_PCT` | 0.60 | Fraction sold at TP1 |
| `TRAILING_TRIGGER_PCT` | 0.012 | Start trailing after +1.2% gain |
| `TRAILING_DISTANCE_PCT` | 0.006 | Trail 0.6% below running high |
| `POSITION_SIZE_PCT` | 0.22 | 22% of free capital per trade |
| `MAX_POSITIONS` | 4 | Max simultaneous open positions |
| `REGIME_THRESHOLD_BUMP_RANGING` | 8 | Extra pts required in ranging market |
| `REGIME_THRESHOLD_BUMP_BEAR` | 15 | Extra pts required in bear market |

SL/TP ATR multipliers and bounds are in `strategies/gary_momentum.py` class constants (`_SL_ATR`, `_TP1_ATR`, `_TP2_ATR`, etc.).
