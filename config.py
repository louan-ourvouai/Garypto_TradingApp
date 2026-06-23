"""
Garypto — Central Configuration
All settings loaded from .env with sensible defaults.
"""

import os
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from dotenv import load_dotenv
from colorama import init, Fore, Style

init(autoreset=True)
load_dotenv()


class Config:
    # ── Binance API ─────────────────────────────────────────────────────────
    BINANCE_API_KEY: str = os.getenv("BINANCE_API_KEY", "")
    BINANCE_SECRET_KEY: str = os.getenv("BINANCE_SECRET_KEY", "")

    # ── Mode ─────────────────────────────────────────────────────────────────
    # "paper" = simulated trades with virtual capital (safe default)
    # "live"  = real Binance orders, uses actual USDT balance
    TRADING_MODE: str = os.getenv("TRADING_MODE", "paper")

    # Testnet flag — wired into the Binance Client constructor
    USE_TESTNET: bool = os.getenv("BINANCE_TESTNET", "false").lower() == "true"

    # Explicit live-mode consent guard (must equal "yes" to enable live trading)
    I_UNDERSTAND_LIVE_RISK: str = os.getenv("I_UNDERSTAND_LIVE_RISK", "")

    # Virtual capital used in paper mode (real balance used in live mode)
    TESTNET_CAPITAL: float = float(os.getenv("TESTNET_CAPITAL", "100"))

    # Whether the engine is actively looking for trades (toggled from dashboard)
    TRADING_ENABLED: bool = os.getenv("TRADING_ENABLED", "false").lower() == "true"

    # Set True by --no-trade CLI flag: prevents restoring saved trading state
    FORCE_NO_TRADE: bool = False
    # Set True by --live / --paper CLI flag: prevents restoring saved mode
    MODE_EXPLICIT: bool = False

    # ── Futures (Tier 2+ feature) ─────────────────────────────────────────────
    # List symbols to route to USD-M futures execution (e.g. "BTCUSDT,ETHUSDT").
    # Empty by default — all pairs trade on spot.
    FUTURES_PAIRS: list = [
        s.strip() for s in os.getenv("FUTURES_PAIRS", "").split(",") if s.strip()
    ]
    FUTURES_LEVERAGE: int = int(os.getenv("FUTURES_LEVERAGE", "1"))   # 1 = no leverage
    FUTURES_MARGIN_TYPE: str = os.getenv("FUTURES_MARGIN_TYPE", "ISOLATED")

    # ── Capital Tier Framework ────────────────────────────────────────────────
    # Tier 1 ($50–500):  Spot only, 10 pairs, conservative
    # Tier 2 ($500–2k):  WebSocket features, Futures unlock
    # Tier 3 ($2k+):     Funding arbitrage module
    TIER2_CAPITAL_THRESHOLD: float = 500.0
    TIER3_CAPITAL_THRESHOLD: float = 2000.0

    # ── Strategy: GaryEdge v3 ────────────────────────────────────────────────
    # 6-factor scoring (0–100). Enter when score >= threshold.
    # Tier 1 default: 70 (raised from 62 — fewer but higher-conviction trades
    # to overcome fee drag at small capital).
    ENTRY_THRESHOLD: int = 70

    # SL/TP are ATR-based (computed in strategy); these are fallback bounds.
    STOP_LOSS_PCT: float = 0.012     # fallback −1.2 %
    TAKE_PROFIT_PCT: float = 0.045   # fallback +4.5 % (TP2)

    # Close position after N hours regardless of SL/TP
    TIME_STOP_HOURS: float = 3.0

    # Partial exit: close PARTIAL_EXIT_PCT of the position at TP1,
    # then move SL to breakeven and let the rest ride to TP2.
    PARTIAL_EXIT_PCT: float = 0.60   # 60 % closed at first target

    # ── Fee-aware signal filter ───────────────────────────────────────────────
    # Reject signals where the raw (unbounded) TP1 distance is less than
    # FEE_FILTER_MULTIPLIER × round-trip fee (2 × 0.1% = 0.2%).
    # At 3×: minimum required move = 0.6% — ensures fee drag is covered.
    FEE_RATE: float = 0.001           # 0.1% Binance taker fee per side
    FEE_FILTER_MULTIPLIER: float = 3.0

    # ── Session filter ────────────────────────────────────────────────────────
    # Only OPEN new positions during high-liquidity UTC windows.
    # Existing positions are always monitored regardless of session.
    TRADE_SESSIONS: list = [(8, 22)]   # London + US sessions

    # ── BTC regime / macro filter ─────────────────────────────────────────────
    BTC_TREND_FILTER: bool = True
    ADX_MIN_TRENDING: float = 20.0
    REGIME_SIZE_BULL:    float = 1.0
    REGIME_SIZE_RANGING: float = 0.6
    REGIME_SIZE_BEAR:    float = 0.4
    REGIME_SIZE_UNKNOWN: float = 0.7
    REGIME_THRESHOLD_BUMP_RANGING: int = 8
    REGIME_THRESHOLD_BUMP_BEAR:    int = 15
    REGIME_THRESHOLD_BUMP_UNKNOWN: int = 5
    REGIME_REFRESH_CYCLES: int = 10

    # ── Trailing stop ─────────────────────────────────────────────────────────
    TRAILING_TRIGGER_PCT:  float = 0.012
    TRAILING_DISTANCE_PCT: float = 0.006

    # ── Correlation / tier caps ───────────────────────────────────────────────
    MAX_POSITIONS_PER_TIER: int = 2
    MARKET_CAP_TIERS: dict = {
        "mega":  ["BTCUSDT", "ETHUSDT", "BNBUSDT"],
        "large": ["SOLUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT", "AVAXUSDT",
                  "LINKUSDT", "MATICUSDT"],
    }

    # Tier 1 sizing: 30% per trade, max 3 concurrent (max deployed = 90% of capital).
    # At $100 this gives ~$30 positions — above $10 min-notional on all target pairs.
    POSITION_SIZE_PCT: float = 0.30
    MAX_POSITIONS: int = 3

    # ── Risk Management ───────────────────────────────────────────────────────
    # Kill switch at −30% (tuition account: reassess before resuming).
    KILL_SWITCH_PCT: float = 0.30
    DAILY_LOSS_LIMIT_PCT: float = 0.10   # Pause for the day at −10 %

    # ── Cooldowns ─────────────────────────────────────────────────────────────
    TRADE_COOLDOWN_MINUTES: int = 30
    LOSS_COOLDOWN_MINUTES: int = 60

    # ── Trading Pairs (Tier 1: 10 most liquid USDT pairs) ─────────────────────
    # Reduced from 30 → 10 to cut API load from ~60 REST calls/cycle to ~20.
    # All pairs have >$500M daily volume — best fills at small size.
    # NOTE: MATICUSDT was renamed POLUSDT on Binance in Sep 2024.
    #       If you get symbol errors, replace MATICUSDT with POLUSDT.
    TRADING_PAIRS: list = [
        "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT",
        "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "MATICUSDT",
    ]

    # ── Engine ────────────────────────────────────────────────────────────────
    CYCLE_SECONDS: int = 30
    DATA_FETCH_TIMEOUT: int = 10
    KLINE_LIMIT: int = 100
    KLINE_INTERVAL: str = "5m"

    # Binance Spot API clusters (tried in order if the main one is unreachable)
    BINANCE_CLUSTERS: list = [
        "https://api.binance.com",
        "https://api1.binance.com",
        "https://api2.binance.com",
        "https://api3.binance.com",
    ]

    # ── API Rate Limit Tracking ───────────────────────────────────────────────
    # Binance enforces 1,200 weight/minute on Spot REST.
    # At 10 pairs × 2 kline calls = 20 weight per cycle — well within budget.
    API_WEIGHT_LIMIT: int = 1200
    API_WEIGHT_WARN_PCT: float = 0.75   # warn at 75% (900/1200)

    # ── Dashboard ─────────────────────────────────────────────────────────────
    DASHBOARD_PORT: int = int(os.getenv("DASHBOARD_PORT", "5000"))
    # Fallback is a dev-only placeholder. ALWAYS set FLASK_SECRET_KEY in .env for production.
    FLASK_SECRET_KEY: str = os.getenv("FLASK_SECRET_KEY", "dev-only-insecure-change-me")

    # ── Notifications ─────────────────────────────────────────────────────────
    TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID", "")

    # ── Persistence ───────────────────────────────────────────────────────────
    DATA_DIR: Path = Path("data")
    LOGS_DIR: Path = Path("logs")
    DB_PATH: str = "data/garypto.db"

    # ── Helpers ───────────────────────────────────────────────────────────────
    @classmethod
    def is_live(cls) -> bool:
        return cls.TRADING_MODE == "live"

    @classmethod
    def is_paper(cls) -> bool:
        return cls.TRADING_MODE == "paper"

    @classmethod
    def capital_tier(cls, capital: float) -> int:
        """Return 1, 2, or 3 based on current capital level."""
        if capital >= cls.TIER3_CAPITAL_THRESHOLD:
            return 3
        if capital >= cls.TIER2_CAPITAL_THRESHOLD:
            return 2
        return 1

    @classmethod
    def round_trip_fee(cls) -> float:
        """Total fee for one buy + one sell (both sides)."""
        return cls.FEE_RATE * 2

    @classmethod
    def validate(cls) -> list[str]:
        """Return a list of configuration errors. Empty list = OK."""
        errors = []
        if not cls.BINANCE_API_KEY:
            errors.append("BINANCE_API_KEY is not set in .env")
        if not cls.BINANCE_SECRET_KEY:
            errors.append("BINANCE_SECRET_KEY is not set in .env")
        if cls.TRADING_MODE == "live" and cls.I_UNDERSTAND_LIVE_RISK != "yes":
            errors.append(
                "LIVE mode requires I_UNDERSTAND_LIVE_RISK=yes in .env — "
                "read SKILL.md risk controls before enabling"
            )
        return errors


def setup_logging() -> logging.Logger:
    Config.DATA_DIR.mkdir(exist_ok=True)
    Config.LOGS_DIR.mkdir(exist_ok=True)

    logger = logging.getLogger("garypto")
    logger.setLevel(logging.INFO)

    if logger.handlers:
        return logger

    fmt_file = logging.Formatter(
        "%(asctime)s [%(levelname)-8s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fmt_console = logging.Formatter(
        f"{Fore.CYAN}%(asctime)s{Style.RESET_ALL} "
        f"[%(levelname)-8s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    fh = RotatingFileHandler(
        Config.LOGS_DIR / "garypto.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    fh.setFormatter(fmt_file)

    ch = logging.StreamHandler()
    ch.setFormatter(fmt_console)

    logger.addHandler(fh)
    logger.addHandler(ch)

    return logger
