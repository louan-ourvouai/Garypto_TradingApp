[app]
title = FreeAlphaBot
package.name = freealphabot
package.domain = org.freealphabot

# The main entry point
source.main = android_main.py

# Source files to include (let's include everything in the current directory)
source.dir = .
source.include_exts = py,png,jpg,kv,atlas

# Version
version = 1.0

# Requirements
# Kivy, python-binance, and its async dependencies
requirements = python3,kivy,aiohttp,python-binance,python-dotenv,chardet,idna,multidict,yarl,attrs,websockets,ujson,regex

# Orientations
orientation = portrait

# Permissions
android.permissions = INTERNET,WAKE_LOCK

# Android specific
android.api = 33
android.minapi = 21

# Whitelist
android.whitelist = lib-dynload/

[buildozer]
log_level = 2
warn_on_root = 1
