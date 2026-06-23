#!/bin/bash
# ===========================================
# Free Alpha Bot - Termux Setup Script
# Run this on your Android phone in Termux
# ===========================================

echo "======================================"
echo "  Free Alpha Bot - Termux Setup"
echo "======================================"

# Update Termux
echo "[1/5] Updating Termux..."
pkg update -y && pkg upgrade -y

# Install Python
echo "[2/5] Installing Python..."
pkg install python -y

# Install pip packages
echo "[3/5] Installing Python packages..."
pip install python-binance python-dotenv aiohttp

# Create directories
echo "[4/5] Creating directories..."
mkdir -p ~/trading_bot/data

# Create .env file
echo "[5/5] Creating config file..."
cat > ~/trading_bot/.env << 'EOF'
# Binance API Keys (REQUIRED)
# Get from: https://testnet.binance.vision/
BINANCE_API_KEY=YOUR_API_KEY_HERE
BINANCE_SECRET_KEY=YOUR_SECRET_KEY_HERE
BINANCE_TESTNET=true

# Trading Config
INITIAL_CAPITAL=100
EOF

echo ""
echo "======================================"
echo "  Setup Complete!"
echo "======================================"
echo ""
echo "Next steps:"
echo "1. Edit your API keys:"
echo "   nano ~/trading_bot/.env"
echo ""
echo "2. Copy mobile_bot.py to ~/trading_bot/"
echo ""
echo "3. Run the bot:"
echo "   cd ~/trading_bot"
echo "   python mobile_bot.py"
echo ""
echo "To keep it running in background:"
echo "   nohup python mobile_bot.py > bot.log 2>&1 &"
echo ""
