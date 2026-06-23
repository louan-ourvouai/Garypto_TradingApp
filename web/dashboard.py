"""
Flask dashboard + SocketIO API for Garypto.
The engine runs in a background thread and emits events here.
REST endpoints handle controls (start/stop, mode switch, reset).
"""

import json
import logging
import os
import pathlib
import re
from flask import Flask, g, render_template, jsonify, request, make_response
from flask_socketio import SocketIO, emit

from config import Config
from db.models import init_db

logger = logging.getLogger("garypto.dashboard")

# ── IP Access Control ─────────────────────────────────────────────────────────

IP_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "ip_config.json")

# Routes that mutate state — blocked for read-only users
_WRITE_ROUTES = {"/api/start", "/api/stop", "/api/mode", "/api/capital",
                 "/api/consolidate", "/api/reset", "/api/settings/save"}


def _load_ip_config():
    try:
        with open(IP_CONFIG_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"whitelist": [], "blacklist": []}


def _save_ip_config(cfg):
    os.makedirs(os.path.dirname(IP_CONFIG_PATH), exist_ok=True)
    with open(IP_CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


def _get_client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or ""


def _access_level(ip: str) -> str:
    """Return 'full', 'readonly', or 'blocked'."""
    cfg = _load_ip_config()
    if ip in cfg.get("blacklist", []):
        return "blocked"
    if not cfg.get("whitelist") or ip in cfg["whitelist"]:
        return "full"
    return "readonly"

# ── Flask app ─────────────────────────────────────────────────────────────────
app = Flask(__name__, static_folder='../images', static_url_path='/images')
app.config["SECRET_KEY"] = Config.FLASK_SECRET_KEY

socketio = SocketIO(
    app,
    async_mode="eventlet",
    cors_allowed_origins="*",
    logger=False,
    engineio_logger=False,
)

# ── IP middleware ─────────────────────────────────────────────────────────────

@app.before_request
def enforce_ip_access():
    ip = _get_client_ip()
    level = _access_level(ip)
    g.access_level = level
    if level == "blocked":
        return jsonify({"error": "Access denied"}), 403
    if level == "readonly" and request.path in _WRITE_ROUTES and request.method == "POST":
        return jsonify({"error": "Read-only access — your IP is not whitelisted"}), 403


# ── Lazy import to avoid circular dependency; engine wires up after Flask init
def _engine():
    from core.engine import engine as _e
    return _e


# ── Page ─────────────────────────────────────────────────────────────────────

def _read_version():
    import subprocess
    base = pathlib.Path(__file__).parent.parent
    try:
        ver = (base / "VERSION").read_text().strip()
    except Exception:
        ver = "?"
    # Try git first; fall back to data/commit.txt (useful on VPS without git in PATH)
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=base, stderr=subprocess.DEVNULL, text=True
        ).strip()
    except Exception:
        try:
            sha = (base / "data" / "commit.txt").read_text().strip()
        except Exception:
            sha = ""
    return f"v{ver}+{sha}" if sha else f"v{ver}"

@app.route("/")
def index():
    resp = make_response(render_template("index.html", version=_read_version()))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


# ── REST API ──────────────────────────────────────────────────────────────────

@app.route("/api/state")
def api_state():
    """Full snapshot — used on page load."""
    return jsonify(_engine().get_full_state())


@app.route("/api/start", methods=["POST"])
def api_start():
    _engine().start_trading()
    return jsonify({"ok": True, "trading": True})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    _engine().stop_trading()
    return jsonify({"ok": True, "trading": False})


@app.route("/api/mode", methods=["POST"])
def api_mode():
    """Switch between paper and live."""
    data = request.get_json(silent=True) or {}
    mode = data.get("mode", "paper")
    if mode not in ("paper", "live"):
        return jsonify({"error": "mode must be 'paper' or 'live'"}), 400
    e = _engine()
    if mode == "live" and not e.api_connected:
        return jsonify({"error": "Live mode requires valid Binance API credentials"}), 400
    e.set_mode(mode)
    return jsonify({"ok": True, "mode": mode})


@app.route("/api/capital", methods=["POST"])
def api_capital():
    """Set paper mode starting capital."""
    data = request.get_json(silent=True) or {}
    try:
        amount = float(data.get("amount", 100))
        if amount < 10:
            return jsonify({"error": "Minimum capital is $10"}), 400
        _engine().set_paper_capital(amount)
        return jsonify({"ok": True, "capital": amount})
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid amount"}), 400


@app.route("/api/consolidate", methods=["POST"])
def api_consolidate():
    """Convert all non-USDT balances to USDT (live mode only)."""
    e = _engine()
    if e.mode != "live":
        return jsonify({"error": "Only available in live mode"}), 400
    balance = e.consolidate_to_usdt()
    return jsonify({"ok": True, "usdt_balance": balance})


@app.route("/api/reset", methods=["POST"])
def api_reset():
    """Reset portfolio and risk state."""
    data = request.get_json(silent=True) or {}
    amount = float(data.get("amount", Config.TESTNET_CAPITAL))
    e = _engine()
    old_stats = e._portfolio.get_stats(e._prices)
    old_mode  = e.mode
    e._portfolio.reset(amount)
    e._risk.reset()
    e._clear_thinking()
    Config.TESTNET_CAPITAL = amount

    mode_label = "📄 Paper" if old_mode == "paper" else "⚡ Live"
    e._send_telegram(
        f"↺ Portfolio Reset — {mode_label}\n\n"
        f"📊 Closed Session\n"
        f"Trades: {old_stats['total_trades']} "
        f"({old_stats['wins']}W / {old_stats['losses']}L)\n\n"
        f"🆕 New Session\n"
        f"Starting capital: ${amount:.2f}"
    )

    # Push fresh (zeroed) state to all connected browsers immediately
    fresh_stats = e._portfolio.get_stats(e._prices)
    e._emit("portfolio_reset", {
        "capital": amount,
        "stats": fresh_stats,
        "positions": [],
        "recent_trades": [],
        "pnl_history": [],
    })

    return jsonify({"ok": True, "capital": amount})


@app.route("/api/trades")
def api_trades():
    limit = request.args.get("limit", 50, type=int)
    return jsonify(_engine()._portfolio.get_recent_trades(limit))


@app.route("/api/pnl_history")
def api_pnl_history():
    return jsonify(_engine()._portfolio.get_pnl_history())


@app.route("/api/positions")
def api_positions():
    e = _engine()
    return jsonify(e._portfolio.get_positions(e._prices))


@app.route("/api/strategy")
def api_strategy():
    from strategies.gary_momentum import GaryMomentum
    return jsonify({
        "name": GaryMomentum.NAME,
        "description": GaryMomentum.STRATEGY_DESCRIPTION,
        "entry_threshold": Config.ENTRY_THRESHOLD,
        "stop_loss_pct": Config.STOP_LOSS_PCT * 100,
        "take_profit_pct": Config.TAKE_PROFIT_PCT * 100,
        "time_stop_hours": Config.TIME_STOP_HOURS,
        "position_size_pct": Config.POSITION_SIZE_PCT * 100,
        "max_positions": Config.MAX_POSITIONS,
        "kill_switch_pct": Config.KILL_SWITCH_PCT * 100,
    })


# ── IP management ────────────────────────────────────────────────────────────

@app.route("/api/access")
def api_access():
    """Returns the access level of the calling IP."""
    ip = _get_client_ip()
    return jsonify({"ip": ip, "access": _access_level(ip)})


@app.route("/api/ip-config", methods=["GET"])
def api_ip_config_get():
    if g.get("access_level") != "full":
        return jsonify({"error": "Whitelisted access required"}), 403
    return jsonify(_load_ip_config())


@app.route("/api/ip-config", methods=["POST"])
def api_ip_config_post():
    if g.get("access_level") != "full":
        return jsonify({"error": "Whitelisted access required"}), 403
    data = request.get_json(silent=True) or {}
    action = data.get("action")   # "add" | "remove"
    list_  = data.get("list")     # "whitelist" | "blacklist"
    ip     = data.get("ip", "").strip()
    if action not in ("add", "remove") or list_ not in ("whitelist", "blacklist") or not ip:
        return jsonify({"error": "Provide action, list, and ip"}), 400
    cfg = _load_ip_config()
    if action == "add":
        if ip not in cfg[list_]:
            cfg[list_].append(ip)
    else:
        cfg[list_] = [x for x in cfg[list_] if x != ip]
    _save_ip_config(cfg)
    return jsonify({"ok": True, "config": cfg})


# ── Settings (credentials) ───────────────────────────────────────────────────

_ENV_PATH = pathlib.Path(__file__).parent.parent / ".env"

_ALLOWED_KEYS = {
    "binance_api_key":    "BINANCE_API_KEY",
    "binance_secret_key": "BINANCE_SECRET_KEY",
    "telegram_bot_token": "TELEGRAM_BOT_TOKEN",
    "telegram_chat_id":   "TELEGRAM_CHAT_ID",
}


def _write_env(updates: dict):
    """Update or append key=value pairs in the .env file. Values must not contain newlines."""
    try:
        text = _ENV_PATH.read_text(encoding="utf-8") if _ENV_PATH.exists() else ""
    except Exception:
        text = ""
    for env_key, value in updates.items():
        value = value.replace("\n", "").replace("\r", "")
        pattern = re.compile(rf"^({re.escape(env_key)}\s*=).*", re.MULTILINE)
        if pattern.search(text):
            text = pattern.sub(rf"\g<1>{value}", text)
        else:
            text = text.rstrip("\n") + f"\n{env_key}={value}\n"
    _ENV_PATH.write_text(text, encoding="utf-8")


@app.route("/api/settings/status")
def api_settings_status():
    """Returns which credential groups are configured — booleans only, no values."""
    return jsonify({
        "binance_configured": bool(Config.BINANCE_API_KEY and Config.BINANCE_SECRET_KEY),
        "telegram_configured": bool(Config.TELEGRAM_BOT_TOKEN and Config.TELEGRAM_CHAT_ID),
    })


@app.route("/api/settings/save", methods=["POST"])
def api_settings_save():
    """Write credentials to .env and hot-reload Config. Values are never returned."""
    if g.get("access_level") != "full":
        return jsonify({"error": "Whitelisted access required"}), 403
    data = request.get_json(silent=True) or {}
    env_updates = {}
    for field, env_key in _ALLOWED_KEYS.items():
        val = (data.get(field) or "").strip()
        if val:
            env_updates[env_key] = val

    if not env_updates:
        return jsonify({"error": "No valid fields provided"}), 400

    try:
        _write_env(env_updates)
    except Exception as e:
        return jsonify({"error": f"Could not write .env: {e}"}), 500

    # Hot-reload into running Config so a restart is not required
    if "BINANCE_API_KEY"    in env_updates: Config.BINANCE_API_KEY    = env_updates["BINANCE_API_KEY"]
    if "BINANCE_SECRET_KEY" in env_updates: Config.BINANCE_SECRET_KEY = env_updates["BINANCE_SECRET_KEY"]
    if "TELEGRAM_BOT_TOKEN" in env_updates: Config.TELEGRAM_BOT_TOKEN = env_updates["TELEGRAM_BOT_TOKEN"]
    if "TELEGRAM_CHAT_ID"   in env_updates: Config.TELEGRAM_CHAT_ID   = env_updates["TELEGRAM_CHAT_ID"]

    # Re-verify connections with updated credentials
    eng = _engine()
    if "BINANCE_API_KEY" in env_updates or "BINANCE_SECRET_KEY" in env_updates:
        eng.recheck_api_connection()
    if "TELEGRAM_BOT_TOKEN" in env_updates or "TELEGRAM_CHAT_ID" in env_updates:
        eng.recheck_telegram_connection()

    return jsonify({
        "ok": True,
        "updated": list(env_updates.keys()),
        "binance_configured": bool(Config.BINANCE_API_KEY and Config.BINANCE_SECRET_KEY),
        "telegram_configured": bool(Config.TELEGRAM_BOT_TOKEN and Config.TELEGRAM_CHAT_ID),
        "api_connected": eng.api_connected,
        "telegram_connected": eng.telegram_connected,
    })


# ── Diagnostics ──────────────────────────────────────────────────────────────

@app.route("/api/verify")
def api_verify():
    """Run all interaction checks and return status for each."""
    import time
    import sqlite3
    import os
    import requests as req

    results = []
    eng = _engine()

    def check(name, fn):
        t0 = time.time()
        try:
            detail = fn()
            ms = int((time.time() - t0) * 1000)
            results.append({"name": name, "status": "ok", "detail": detail, "ms": ms})
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            results.append({"name": name, "status": "error", "detail": str(e)[:150], "ms": ms})

    def skip(name, detail):
        results.append({"name": name, "status": "skip", "detail": detail, "ms": 0})

    # Flask server (trivially OK — we're responding)
    results.append({"name": "Flask API", "status": "ok", "detail": "Server responding", "ms": 0})

    # Trading engine
    def test_engine():
        if eng._client is None:
            raise RuntimeError("Engine not initialized")
        return f"Mode: {eng.mode} | Running: {eng.running}"
    check("Trading engine", test_engine)

    # Binance connectivity
    def test_ping():
        eng._client.ping()
        return "Ping successful"
    check("Binance connectivity", test_ping)

    # Binance market data
    def test_market_data():
        data = eng._collector.get_market_data("BTCUSDT")
        if data is None:
            raise RuntimeError("No data returned for BTCUSDT")
        return f"BTCUSDT @ ${data['price']:.2f}"
    check("Binance market data", test_market_data)

    # Binance account — show key asset balances with USD value
    def test_account():
        account = eng._client.get_account()
        all_balances = {b["asset"]: float(b["free"]) + float(b["locked"])
                        for b in account["balances"]}

        def price_usdt(symbol):
            try:
                t = eng._client.get_symbol_ticker(symbol=symbol)
                return float(t["price"])
            except Exception:
                return None

        assets = ["EUR", "USDT", "USDC", "BTC", "ETH"]
        parts = []
        for asset in assets:
            qty = all_balances.get(asset, 0.0)
            if asset in ("USDT", "USDC"):
                usd = qty
                parts.append(f"{asset}: ${usd:.2f}")
            elif asset == "EUR":
                p = price_usdt("EURUSDT")
                usd = qty * p if p else None
                val = f" (≈${usd:.2f})" if usd is not None else ""
                parts.append(f"EUR: {qty:.2f}{val}")
            elif asset == "BTC":
                p = price_usdt("BTCUSDT")
                usd = qty * p if p else None
                val = f" (≈${usd:.2f})" if usd is not None else ""
                parts.append(f"BTC: {qty:.6f}{val}")
            elif asset == "ETH":
                p = price_usdt("ETHUSDT")
                usd = qty * p if p else None
                val = f" (≈${usd:.2f})" if usd is not None else ""
                parts.append(f"ETH: {qty:.6f}{val}")
        return " | ".join(parts)
    check("Binance account", test_account)
    # Sync engine flag if the live test just proved the connection works
    if results[-1]["status"] == "ok" and not eng.api_connected:
        eng.api_connected = True
        eng._emit_connection_status()

    # SQLite database
    def test_db():
        conn = sqlite3.connect(Config.DB_PATH)
        count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        conn.close()
        return f"{count} trade(s) in DB"
    check("SQLite database", test_db)

    # State files
    def test_files():
        items = []
        for path in [f"data/portfolio_{eng.mode}.json", "data/risk_state.json"]:
            label = os.path.basename(path)
            items.append(label + (" ✓" if os.path.exists(path) else " (will be created)"))
        return " | ".join(items)
    check("State files", test_files)

    # CoinGecko API
    def test_coingecko():
        resp = req.get("https://api.coingecko.com/api/v3/ping", timeout=5)
        resp.raise_for_status()
        return "Reachable"
    check("CoinGecko API", test_coingecko)

    # Fear & Greed API
    def test_fear_greed():
        resp = req.get("https://api.alternative.me/fng/?limit=1", timeout=5)
        resp.raise_for_status()
        d = resp.json()
        val = d["data"][0]["value"]
        label = d["data"][0]["value_classification"]
        return f"Index: {val} — {label}"
    check("Fear & Greed API", test_fear_greed)

    # Telegram — send a real test message to the configured chat
    if Config.TELEGRAM_BOT_TOKEN and Config.TELEGRAM_CHAT_ID:
        def test_telegram():
            base = f"https://api.telegram.org/bot{Config.TELEGRAM_BOT_TOKEN}"
            # Get bot username
            me = req.get(f"{base}/getMe", timeout=5)
            me.raise_for_status()
            username = me.json()["result"]["username"]
            # Send test message
            from datetime import datetime as _dt
            msg = (
                f"✅ Garypto — connexion Telegram confirmée\n"
                f"Heure : {_dt.now().strftime('%d/%m/%Y %H:%M:%S')}"
            )
            send = req.post(
                f"{base}/sendMessage",
                json={"chat_id": Config.TELEGRAM_CHAT_ID, "text": msg},
                timeout=5,
            )
            send.raise_for_status()
            return f"Bot: @{username} — message envoyé ✓"
        check("Telegram API", test_telegram)
        # Sync engine flag if the live test proved Telegram works
        if results[-1]["status"] == "ok" and not eng.telegram_connected:
            eng.telegram_connected = True
            eng._emit_connection_status()
    else:
        skip("Telegram API", "Not configured — add token & chat ID via 🔑 Keys")

    # SocketIO (always active if Flask is running)
    results.append({"name": "SocketIO", "status": "ok", "detail": "Wired & active", "ms": 0})

    return jsonify(results)


# ── SocketIO events ───────────────────────────────────────────────────────────

@socketio.on("connect")
def on_connect():
    logger.debug("Dashboard client connected")
    eng = _engine()
    try:
        state = eng.get_full_state()
        emit("init", state)  # only to this connecting client, not broadcast
    except Exception as e:
        logger.debug(f"Init emit failed: {e}")
    try:
        emit("connection_status", {
            "api_connected": eng.api_connected,
            "telegram_connected": eng.telegram_connected,
        })
    except Exception:
        pass


@socketio.on("disconnect")
def on_disconnect():
    logger.debug("Dashboard client disconnected")


# ── Init ──────────────────────────────────────────────────────────────────────

def create_app():
    init_db(Config.DB_PATH)
    # Wire SocketIO into the engine
    from core.engine import engine
    engine.set_socketio(socketio)
    return app, socketio
