import asyncio, ipaddress, json, logging, os, re, shutil, socket, sys, tempfile, threading, uuid
import urllib.request
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from dotenv import load_dotenv
load_dotenv()

import yt_dlp
from telethon import TelegramClient, events, Button, types

import scraper
from uploader import fast_upload

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("telethon").setLevel(logging.WARNING)
log = logging.getLogger("bot")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DATA = Path(os.getenv("DATA_DIR") or "data")
DATA.mkdir(parents=True, exist_ok=True)
COOKIES = Path(os.getenv("COOKIES_FILE") or "cookies.txt")
MAX_BYTES = min(int(os.getenv("MAX_MB") or 2000), 2000) * 1024 * 1024
MAX_ITEMS = int(os.getenv("MAX_ITEMS") or 50)
slots = asyncio.Semaphore(int(os.getenv("MAX_JOBS") or 3))
probe_slots = asyncio.Semaphore(3)

VIDEO = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
AUDIO = {".mp3", ".m4a", ".opus", ".ogg", ".aac", ".flac", ".wav"}
IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic"}
YOUTUBE = ("youtube.com", "youtu.be")
GALLERY_SITES = ("instagram.com", "x.com", "twitter.com", "reddit.com", "pinterest.com",
                 "pin.it", "tumblr.com", "imgur.com", "flickr.com", "bsky.app")
SOCIAL = ("facebook.com", "fb.watch", "tiktok.com")

client: TelegramClient = None
pending: dict = {}      # token -> (user_id, url)
active: dict = {}       # user_id -> Job
cache: dict = {}        # (url, mode) -> (media, caption)


class Cancelled(Exception):
    pass
