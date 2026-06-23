# How to Get a Free-For-Life VPS (Oracle Cloud)

This guide shows you how to get a Cloud Server (VPS) that is **Always Free** (not a trial).

## Step 1: Sign Up
1. Go to [Oracle Cloud Free Tier](https://www.oracle.com/cloud/free/).
2. Click **Start for Free**.
3. **Important:** You need a credit card for identity verification, but they will **not charge you** if you stick to the "Always Free" resources.

## Step 2: Create the Server (VM)
1. Once logged in, go to **Instances** -> **Create Instance**.
2. **Name:** `trading-bot-server`.
3. **Image/OS:** Keep default (Oracle Linux or Ubuntu).
4. **Shape (Crucial Step):**
   - Click "Change Shape".
   - Select **Ampere** (ARM) series.
   - Select **VM.Standard.A1.Flex**.
   - Set OCPUs to **4** and Memory to **24 GB**.
   - *Note: If acceptable shapes are not available, try a different "Availability Domain" or keep checking back.*
5. **Networking:** Ensure "Assign a public IPv4 address" is checked.
6. **SSH Keys:**
   - Click "Save Private Key" (Download this! You need it to login).
7. Click **Create**.

## Step 3: Connect to Server
Use a terminal (PowerShell on Windows, Terminal on Mac/Linux).
Replace `key.key` with your downloaded key path and `IP` with your server IP.

```bash
# Set permission for key (Mac/Linux only)
chmod 400 key.key

# Connect
ssh -i key.key ubuntu@YOUR_SERVER_IP
```

## Step 4: Install & Run Bot
Once connected to the black server screen:

```bash
# 1. Update system
sudo apt update && sudo apt upgrade -y

# 2. Install Python & Tools
sudo apt install python3-pip git screen -y

# 3. Open firewall (for dashboard)
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 5000 -j ACCEPT
sudo netfilter-persistent save

# 4. Upload your code
# (Simplest way: Copy-paste files, use git, or use FileZilla with SFTP)

# 5. Install requirements
cd free_alpha_bot
pip3 install -r requirements.txt

# 6. Run forever
screen -S bot
python3 main.py
```

To leave it running: Press `Ctrl + A`, then `D`.
To see it again later: `screen -r bot`.
