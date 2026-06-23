# Free Alpha Bot - 24/7 Deployment Guide

Running a trading bot 24/7 requires a computer that never sleeps. Here are the best "tiny server" options, ranging from Free to Cheap.

**Note:** Google Drive and GitHub cannot run code 24/7. Google Drive is for storage, and GitHub is for code hosting. You need a **Compute** server.

---

## Option 1: PythonAnywhere (Easiest & Cheap)
Designed specifically for Python apps.
*   **Cost:** ~$5/month (Hacker plan required for outgoing API requests and "Always-on" tasks)
*   **Setup:**
    1.  Sign up at [pythonanywhere.com](https://www.pythonanywhere.com/)
    2.  Upload your files (or pull from GitHub)
    3.  Open a "Bash" console
    4.  Run `pip install -r requirements.txt`
    5.  Go to the "Tasks" tab and create an "Always-on task" with command: `python3.10 /home/yourusername/free_alpha_bot/main.py`

## Option 2: Oracle Cloud Free Tier (Best Free VPS)
Oracle offers a very generous "Always Free" VPS that is powerful enough for this bot.
*   **Cost:** Free (forever, if available in your region)
*   **Specs:** 1/8 OCPU, 1GB RAM (AMD) or up to 4 OCPU, 24GB RAM (ARM)
*   **Setup:**
    1.  Sign up for Oracle Cloud Free Tier.
    2.  Create a "VM.Standard.E2.1.Micro" instance (Ubuntu).
    3.  Connect via SSH.
    4.  Run the standard Linux setup (see below).

## Option 3: Raspberry Pi (Home Server)
If you have one lying around, this is a perfect use case.
*   **Cost:** One-time purchase hardware (~$35+) + Electricity
*   **Setup:**
    1.  Install Raspberry Pi OS.
    2.  Connect to WiFi.
    3.  Copy files and run.

## Option 4: AWS EC2 (Free for 12 months)
*   **Cost:** Free for first year, then ~$5-10/mo
*   **Setup:** Create "t2.micro" or "t3.micro" instance.

---

## ?? How to set up on any Linux VPS (Oracle, AWS, DigitalOcean)

Once you have a server (VPS) and are connected via terminal (SSH):

1.  **Update & Install Python**
    ```bash
    sudo apt update
    sudo apt install python3-pip python3-venv screen -y
    ```

2.  **Upload your code**
    (You can use `git clone` if you push your code to GitHub, or use FileZilla to upload files)

3.  **Setup Virtual Environment**
    ```bash
    cd free_alpha_bot
    python3 -m venv venv
    source venv/bin/activate
    pip install -r requirements.txt
    ```

4.  **Run with Screen (Keeps it running after disconnect)**
    ```bash
    screen -S trading_bot
    python main.py
    ```
    *   To detach (leave running): Press `Ctrl + A`, then `D`.
    *   To reconnect: `screen -r trading_bot`

---

## ?? Option 5: Docker (Advanced)
If you use a provider like **Fly.io** or have Docker installed.

1.  **Build Image:**
    ```bash
    docker build -t free-alpha-bot .
    ```

2.  **Run Container:**
    ```bash
    docker run -d --name bot --restart unless-stopped \
      -v $(pwd)/data:/app/data \
      --env-file .env \
      free-alpha-bot
    ```
