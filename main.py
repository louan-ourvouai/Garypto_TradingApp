#!/usr/bin/env python3
"""
Garypto — entry point.
Starts the trading engine in a background thread and the Flask dashboard.

Usage
-----
  python main.py              # Paper mode, port 5000
  python main.py --live       # Live mode (requires .env with real keys)
  python main.py --port 8080  # Custom port
"""

import argparse
import os
import sys
import threading
import logging

from config import Config, setup_logging
from db.models import init_db
from web.dashboard import create_app

log = setup_logging()
logger = logging.getLogger("garypto.main")


def parse_args():
    p = argparse.ArgumentParser(description="Garypto Trading Bot")
    p.add_argument("--live",   action="store_true", help="Enable live trading mode")
    p.add_argument("--paper",  action="store_true", help="Paper mode (default)")
    p.add_argument("--port",   type=int, default=Config.DASHBOARD_PORT)
    p.add_argument("--no-trade", action="store_true", help="Start engine but disable trading")
    return p.parse_args()


def start_engine():
    from core.engine import engine
    engine.run()


def _acquire_pid_lock() -> str:
    """Write a PID file; exit if another instance is already running."""
    pid_path = str(Config.DATA_DIR / "garypto.pid")
    if os.path.exists(pid_path):
        try:
            with open(pid_path) as f:
                old_pid = int(f.read().strip())
            # Check if that process is still alive
            os.kill(old_pid, 0)
            logger.error(
                f"Another Garypto instance is already running (PID {old_pid}). "
                "Stop it first or delete data/garypto.pid."
            )
            sys.exit(1)
        except (OSError, ValueError):
            pass  # Process is gone — stale lock, overwrite it
    with open(pid_path, "w") as f:
        f.write(str(os.getpid()))
    return pid_path


def _release_pid_lock(pid_path: str):
    try:
        os.remove(pid_path)
    except OSError:
        pass


def main():
    args = parse_args()

    # Apply mode overrides
    if args.live:
        Config.TRADING_MODE = "live"
        Config.MODE_EXPLICIT = True
        logger.info("⚡ LIVE MODE — real Binance orders will be placed")
    elif args.paper:
        Config.TRADING_MODE = "paper"
        Config.MODE_EXPLICIT = True
        logger.info("📄 Paper mode — simulated trading only")
    else:
        logger.info("No mode flag — will restore mode from last session if available")

    if args.no_trade:
        Config.TRADING_ENABLED = False
        Config.FORCE_NO_TRADE = True
        logger.info("Trading disabled (--no-trade flag)")

    # Init DB
    Config.DATA_DIR.mkdir(exist_ok=True)
    Config.LOGS_DIR.mkdir(exist_ok=True)
    init_db(Config.DB_PATH)

    pid_path = _acquire_pid_lock()

    # Init Flask + wire SocketIO into engine
    app, socketio = create_app()

    # Start engine in background thread
    engine_thread = threading.Thread(target=start_engine, daemon=True, name="engine")
    engine_thread.start()
    logger.info("Engine thread started")

    # Start Flask dashboard (blocking)
    logger.info(f"Dashboard at http://localhost:{args.port}")
    try:
        socketio.run(app, host="0.0.0.0", port=args.port, debug=False, use_reloader=False)
    except KeyboardInterrupt:
        logger.info("Shutting down...")
        from core.engine import engine
        engine.stop()
    finally:
        _release_pid_lock(pid_path)
    sys.exit(0)


if __name__ == "__main__":
    main()
