# How to Create Your Free Alpha Bot APK (Free)

The Python package to build APKs is **Buildozer**.
It compiles your Python code into an Android app using the Android SDK/NDK.

## Method 1: Google Colab (Recommended - Easiest)
Since compiling requires a Linux environment and downloading ~2GB of Android SDKs, using Google's cloud computer is much faster and cleaner than installing everything on your Windows PC.

1. Go to [Google Colab](https://colab.research.google.com/).
2. Click **New Notebook**.
3. Copy-Paste this code into the first cell and press Play:

    ```python
    # 1. Update System & Install Build Tools (Fixed)
    !sudo apt-get update
    !pip install buildozer cython==0.29.33
    !sudo apt-get install -y \
        python3-pip \
        build-essential \
        git \
        python3 \
        python3-dev \
        ffmpeg \
        libsdl2-dev \
        libsdl2-image-dev \
        libsdl2-mixer-dev \
        libsdl2-ttf-dev \
        libportmidi-dev \
        libswscale-dev \
        libavformat-dev \
        libavcodec-dev \
        zlib1g-dev \
        openjdk-17-jdk

    # 2. Upload Your Files
    from google.colab import files
    print("Please upload 'android_main.py' and 'buildozer.spec'...")
    uploaded = files.upload()

    # 3. Build APK (Takes ~15 mins)
    !buildozer android debug

    # 4. Download APK
    from google.colab import files
    import glob
    try:
        apk_path = glob.glob("bin/*.apk")[0]
        files.download(apk_path)
    except IndexError:
        print("Error: No APK found. Check the logs above for build errors.")
    ```
4. When asked, upload the `android_main.py` and `buildozer.spec` files I created for you.
5. Wait for the download!

---

## Method 2: Local Windows Build (Advanced)
If you want to use the `buildozer` package locally on your machine, you must use **WSL** (Windows Subsystem for Linux). It will NOT work in PowerShell/CMD.

### 1. Install WSL (Ubuntu)
Open PowerShell as Administrator and run:
```powershell
wsl --install
```
Restart your computer after it finishes.

### 2. Open Ubuntu
Search for "Ubuntu" in your start menu and open it. It will open a Linux terminal.

### 3. Install Requirements (Inside Ubuntu)
Run these commands in the Ubuntu terminal:
```bash
sudo apt update
sudo apt install -y python3-pip git openjdk-17-jdk unzip python3-dev build-essential
pip3 install buildozer cython==0.29.33
```

### 4. Build the APK
Navigate to your project folder (Windows drives are mounted at `/mnt/c/`):
```bash
# Go to your project folder
cd /mnt/c/Users/YourName/Documents/TradeBot/free_alpha_bot

# Start the build
buildozer android debug
```

**Warning:** The first time you run this locally, it will download about **2GB - 4GB** of Android SDK/NDK data and take 30+ minutes.

---

## Step 3: Install on Phone
1. Send the APK file to your phone.
2. Install it.
3. Open **FreeAlphaBot**.
4. Click **START BOT**.

**Note:** The app has a "WakeLock" feature to keep running 24/7 even when the screen is off.
