# 🐌 Garypto — Automated Crypto Trading Bot

Binance spot trading bot with momentum strategy, real-time AI thinking dashboard, and full P&L tracking.

---

## 🖥️ Server

Runs on any small Linux VPS (e.g. a 2 vCPU / 4 GB box). Recommended baseline:

| Info | Value |
|------|-------|
| **Plan** | 2 vCPU, 4 GB RAM, 40 GB disk |
| **OS** | Ubuntu 22.04 |

---

## 🔌 Connect to the server

Open PowerShell (or any terminal) and run:

```powershell
ssh root@YOUR_SERVER_IP
```

---

## 🚀 First time setup (already done — for reference only)

```bash
# 1. Update server
apt update && apt upgrade -y

# 2. Install dependencies
apt install -y python3-venv python3-pip git screen

# 3. Clone the project
eval "$(ssh-agent -s)"
ssh-add ~/.ssh/deploy_key
git clone git@github.com:YOUR_USERNAME/Garypto.git ~/Garypto
cd ~/Garypto

# 4. Create virtual environment
python3 -m venv venv
source venv/bin/activate

# 5. Install Python packages
pip install -r requirements.txt

# 6. Configure environment
cp .env.example .env
nano .env   # Add your Binance API key and secret
```

---

## ⚙️ .env configuration

```env
BINANCE_API_KEY=your_real_key_here
BINANCE_SECRET_KEY=your_real_secret_here
TRADING_MODE=paper
TESTNET_CAPITAL=100
TRADING_ENABLED=false
DASHBOARD_PORT=5000
FLASK_SECRET_KEY=change-me-to-a-random-secret
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
```

> ⚠️ Never commit your `.env` file — it contains your API keys.

### Get your Binance API keys

1. Go to [binance.com](https://www.binance.com) → Account → API Management
2. Create a new API key (label: `garypto`)
3. Enable **Spot & Margin Trading**, disable withdrawals
4. Copy the key and secret into `.env`

### Set up Telegram notifications (optional)

1. Open Telegram, search for `@BotFather`, send `/newbot`
2. Copy the bot token → paste into `TELEGRAM_BOT_TOKEN`
3. Start a chat with your bot, then visit:
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
4. Copy the `chat.id` value → paste into `TELEGRAM_CHAT_ID`

---

## ▶️ Run the bot

```bash
cd ~/Garypto
source venv/bin/activate

# Paper mode (default — simulated money, safe)
screen -S garypto
python main.py

# Live mode (real Binance orders — use with care)
python main.py --live

# Dashboard only, no auto-trading on start
python main.py --no-trade

# Custom port
python main.py --port 8080

# Detach from screen: press Ctrl+A then D
```

### Reconnect to the bot later
```bash
screen -r garypto
```

### List all running screen sessions
```bash
screen -ls
```

### Stop the bot
```bash
screen -r garypto
# Then press Ctrl+C
```

### Check if the bot is running
```bash
ps aux | grep "python main.py"
```

---

## 🌐 Dashboard

Open in any browser (PC, phone, tablet):
```
http://YOUR_SERVER_IP:5000
```

---

## 🔄 Update the bot (after pushing changes from your PC)

On your PC:
```powershell
cd path/to/Garypto
git add .
git commit -m "your message"
git push
```

GitHub Actions will automatically deploy to the server on every push to `main`.

Or manually on the server:
```bash
cd ~/Garypto
git pull origin main
source venv/bin/activate
pip install -r requirements.txt -q
pkill -f "python main.py"
screen -dmS garypto bash -c "source venv/bin/activate && python main.py"
```

---

## 🤖 GitHub Auto-Deploy

Every push to `main` automatically deploys to the server via GitHub Actions (`.github/workflows/deploy.yml`).

**Required GitHub Secrets** (Settings → Secrets → Actions):

| Secret | Value |
|--------|-------|
| `SERVER_HOST` | your server's IP address |
| `SERVER_SSH_KEY` | content of `~/.ssh/id_ed25519` on the server |

---

## 🛡️ Strategy — GaryMomentum

Scans 22 USDT pairs every 30 seconds. Opens a trade when the total score ≥ 65/100.

### Scoring (5 factors)

| Factor | Max Points | Logic |
|--------|-----------|-------|
| Volume surge | 30 | Current volume ≥ 3× the 20-period average → 30 pts |
| Price momentum | 25 | Last 5-minute candle change ≥ +1.5% → 25 pts |
| EMA alignment | 20 | EMA9 > EMA21 > EMA50 (bullish stack) → 20 pts |
| RSI momentum zone | 15 | RSI between 55–72 (ideal momentum, not overbought) → 15 pts |
| MACD acceleration | 10 | Histogram positive and rising → 10 pts |

### Risk parameters

| Parameter | Value |
|-----------|-------|
| Entry threshold | Score ≥ 65 / 100 |
| Stop Loss | −1.5% |
| Take Profit | +4.5% |
| Risk/Reward ratio | 3:1 |
| Time stop | Auto-close after 6 hours |
| Max simultaneous positions | 4 |
| Per-symbol cooldown after loss | 60 minutes |
| Daily loss pause | −10% of capital |
| Kill switch (drawdown) | −20% of capital |

### Indicators (calculated in-house, no external TA library)

All indicators are computed from raw Binance OHLCV klines using pandas:
- **EMA** (9, 21, 50 periods) — exponential moving average
- **RSI** (14 periods) — relative strength index
- **MACD** — 12/26 EMA diff, 9-period signal line, histogram

---

## 🌊 Dashboard Features

- **Real-time thinking log** — each scoring step streams to the browser live via SocketIO as the engine analyses pairs
- **P&L curve** — Chart.js line chart tracking portfolio value over time
- **Live ticker** — top-bar scrolling price feed for all 22 monitored pairs
- **Start / Stop trading** — toggle auto-trading without restarting the bot
- **Paper / Live switch** — swap modes from the UI
- **Consolidate to USDT** — sells all non-USDT balances ≥ $11 and resets portfolio
- **System diagnostics** — verify Binance connectivity, API keys, and bot health
- **IP access control** — whitelist / blacklist / read-only mode per IP
- **EN / FR language toggle** — full bilingual interface
- **Parallax background** — animated deep-ocean background with scroll parallax effect
- **Mobile-friendly** — bottom tab bar navigation on small screens

---

## 📁 Project Structure

```
config.py                   — Central configuration
strategies/gary_momentum.py — GaryMomentum strategy
collectors/market_data.py   — Binance OHLCV + indicators
executors/order_executor.py — Paper and live order execution
core/engine.py              — Main 30s trading loop
core/portfolio.py           — Position and P&L tracking
core/risk_manager.py        — Kill switch and risk gates
web/dashboard.py            — Flask + SocketIO API
web/templates/index.html    — Dashboard UI
main.py                     — Entry point
```

---

## ⚠️ Disclaimer

Trading cryptocurrencies involves substantial risk. This software is provided as-is. Never trade with money you cannot afford to lose. Always test in paper mode first.
