import os
import re
import json
import time
import hmac
import sqlite3
import logging
import asyncio
from io import BytesIO
from pathlib import Path
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

import discord
from discord.ext import commands
from discord import app_commands
from aiohttp import web


# =========================================================
# CONFIGURATION
# =========================================================

load_dotenv()  # Load .env before reading environment variables

TOKEN = os.getenv("DISCORD_TOKEN")
API_SECRET = os.getenv("DASHBOARD_API_SECRET")
PORT = int(os.getenv("PORT", "8080"))

BOT_OWNER_ID = int(os.getenv("BOT_OWNER_ID", "1510670623754686514"))

DATABASE = Path("rss_league_security.db")
OLD_SETTINGS_FILE = Path("guild_settings.json")
PROFILE_FILE = Path("bot_profile.json")

WEBSITE_URL = "https://rss-league-bot-1.onrender.com"
SUPPORT_URL = "https://discord.gg/QEBmSnPQcc"
