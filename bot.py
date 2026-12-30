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


class Job:
    def __init__(self, chat, generic=False):
        self.chat = chat
        self.generic = generic
        self.cancel = threading.Event()
        self.sent = 0
        self.errors = []
        self.dir = Path(tempfile.mkdtemp(prefix="tgdl_"))
        self.cookies = None
        if COOKIES.is_file():       # private copy: downloaders rewrite cookie files
            self.cookies = str(self.dir / "cookies.txt")
            shutil.copy(COOKIES, self.cookies)

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


# ───────────── Helpers ─────────────
def host_is(url, *domains):
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def is_public_url(url):
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        return all(ipaddress.ip_address(i[4][0]).is_global
                   for i in socket.getaddrinfo(p.hostname, None))
    except (ValueError, OSError):
        return False


def insta_username(url):
    if not host_is(url, "instagram.com"):
        return None
    parts = [p for p in urlparse(url).path.split("/") if p]
    reserved = {"p", "reel", "reels", "tv", "stories", "explore", "share"}
    if len(parts) == 1 and parts[0] not in reserved and re.fullmatch(r"[\w.]+", parts[0]):
        return parts[0]
    return None


ERRORS = (
    (("not a bot",), "YouTube is temporarily restricting this server. Please try again later."),
    (("private", "members-only"), "This content is private and cannot be downloaded."),
    (("login", "log in", "sign in", "cookies", "401"), "This content requires sign-in and is unavailable."),
    (("429", "rate-limit", "too many requests"), "The service is busy. Please try again in a few minutes."),
    (("unsupported url",), "This link is not supported."),
    (("too large", "size limit", "max-filesize"), "This file exceeds the size limit."),
    (("timed out", "timeout", "connection"), "A network problem occurred. Please try again."),
    (("no space",), "The server is out of storage. Please try again later."),
    (("unavailable", "404", "not found", "does not exist"), "This content was not found or was removed."),
)


def human_error(error):
    low = str(error).lower()
    for words, message in ERRORS:
        if any(w in low for w in words):
            return message
    return "We could not process this request. Please try again."


# ───────────── Sending ─────────────
async def run_cmd(*cmd):
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await p.communicate()
    return out


async def media_info(path):
    attrs, thumb = [], path.with_name(path.name + ".thumb.jpg")
    ext = path.suffix.lower()
    if ext not in VIDEO | AUDIO:
        return None, None
    try:
        data = json.loads(await run_cmd("ffprobe", "-v", "error", "-show_streams",
                                        "-show_format", "-of", "json", str(path)))
        duration = int(float(data["format"].get("duration", 0)))
        if ext in AUDIO:
            attrs.append(types.DocumentAttributeAudio(duration=duration, title=path.stem[:100]))
        else:
            stream = next(s for s in data["streams"] if s["codec_type"] == "video")
            w, h = stream["width"], stream["height"]
            rotation = next((int(float(s["rotation"])) for s in stream.get("side_data_list", [])
                             if "rotation" in s), 0)
            if abs(rotation) % 180 == 90:
                w, h = h, w
            attrs.append(types.DocumentAttributeVideo(
                duration=duration, w=w, h=h, supports_streaming=True))
            await run_cmd("ffmpeg", "-y", "-v", "error", "-i", str(path), "-frames:v", "1",
                          "-vf", "scale=320:320:force_original_aspect_ratio=decrease", str(thumb))
    except Exception as e:
        log.warning("Media info failed: %r", e)
    return attrs or None, (str(thumb) if thumb.exists() else None)


async def send_path(job, path):
    job.check()
    size = path.stat().st_size
    if not 0 < size <= MAX_BYTES:
        raise RuntimeError("File is empty or too large")
    ext = path.suffix.lower()
    attrs, thumb = await media_info(path)
    handle = await fast_upload(client, path, job)
    message = await client.send_file(
        job.chat, handle, caption=path.stem[:900], attributes=attrs, thumb=thumb,
        supports_streaming=ext in VIDEO, force_document=ext in IMAGE)
    job.sent += 1
    return message


# ───────────── yt-dlp ─────────────
def base_opts(job):
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "retries": 10,
            "fragment_retries": 10, "extractor_retries": 3, "socket_timeout": 30,
            "skip_unavailable_fragments": False,
            "concurrent_fragment_downloads": int(os.getenv("FRAG_CONNS") or 8)}
    if not job.generic:
        opts["allowed_extractors"] = ["default", "-generic"]
    if job.cookies:
        opts["cookiefile"] = job.cookies
    return opts


def ytdl_download(job, url, mode, folder):
    def hook(_):
        if job.cancel.is_set():
            raise yt_dlp.utils.DownloadCancelled()

    opts = base_opts(job) | {
        "outtmpl": str(folder / "%(title).60B [%(id)s].%(ext)s"),
        "noplaylist": True, "progress_hooks": [hook], "max_filesize": MAX_BYTES,
        "http_chunk_size": 10 * 1024 * 1024,
        "match_filter": yt_dlp.utils.match_filter_func("!is_live"),
    }
    if mode in ("m4a", "mp3"):
        opts["format"] = "ba[ext=m4a]/ba/b" if mode == "m4a" else "ba/b"
        opts["writethumbnail"] = True
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": mode,
             "preferredquality": "320" if mode == "mp3" else "0"},
            {"key": "FFmpegMetadata"}, {"key": "EmbedThumbnail"}]
    else:
        opts["format"] = "bv*+ba/b"
        opts["merge_output_format"] = "mp4"
        opts["postprocessor_args"] = {"merger": ["-movflags", "+faststart"]}
        if mode != "best":
            opts["format_sort"] = [f"res:{mode}", "vcodec:h264", "acodec:aac"]
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    wanted = AUDIO if mode in ("m4a", "mp3") else VIDEO | AUDIO
    files = [p for p in folder.iterdir() if p.suffix.lower() in wanted]
    if not files:
        raise RuntimeError("Content unavailable or too large")
    return max(files, key=lambda p: p.stat().st_size)


def ytdl_info(job, url):
    opts = base_opts(job) | {"noplaylist": True, "extract_flat": "in_playlist",
                             "playlistend": MAX_ITEMS}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


async def ytdl_send(job, url, mode):
    key = (url, mode)
    if key in cache:
        try:
            media, caption = cache[key]
            await client.send_file(job.chat, media, caption=caption)
            job.sent += 1
            return
        except Exception:
            cache.pop(key, None)
    folder = job.dir / uuid.uuid4().hex
    folder.mkdir()
    try:
        job.check()
        try:
            path = await asyncio.to_thread(ytdl_download, job, url, mode, folder)
        except yt_dlp.utils.DownloadCancelled:
            raise Cancelled()
        message = await send_path(job, path)
        cache[key] = (message.media, path.stem[:900])
        if len(cache) > 500:
            cache.pop(next(iter(cache)))
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def playlist(job, url, mode):
    info = await asyncio.to_thread(ytdl_info, job, url)
    urls = [e["url"] for e in info.get("entries") or [] if e and e.get("url")][:MAX_ITEMS]
    if not urls:
        raise RuntimeError("Playlist not found")
    for item in urls:
        job.check()
        try:
            await ytdl_send(job, item, mode)
        except Cancelled:
            raise
        except Exception as e:
            log.warning("Playlist item failed: %s", e)
            job.errors.append(str(e))


# ───────────── gallery-dl ─────────────
async def gallery(job, url):
    folder = job.dir / uuid.uuid4().hex
    errors = job.dir / f"{uuid.uuid4().hex}.log"
    cmd = [sys.executable, "-m", "gallery_dl", "--config-ignore", "-D", str(folder),
           "-o", "output.mode=pipe", "--retries", "5", "--range", f"1-{MAX_ITEMS}",
           "--filesize-max", str(MAX_BYTES)]
    if job.cookies:
        cmd += ["--cookies", job.cookies]
    with errors.open("wb") as error_file:
        proc = await asyncio.create_subprocess_exec(
            *cmd, "--", url, stdout=asyncio.subprocess.PIPE, stderr=error_file,
            env=os.environ | {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})
    count = 0
    try:
        async for line in proc.stdout:          # upload each file as it arrives
            job.check()
            text = line.decode(errors="replace").strip()
            path = Path(text)
            if not text or text.startswith("#") or not path.is_file():
                continue
            count += 1
            try:
                await send_path(job, path)
            except Cancelled:
                raise
            except Exception as e:
                log.warning("Gallery item failed: %s", e)
                job.errors.append(str(e))
            finally:
                path.unlink(missing_ok=True)
        await proc.wait()
        if not count:
            raise RuntimeError(errors.read_text(errors="replace")[-600:] or "Content not found")
        if proc.returncode:
            job.errors.append("Some items failed")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def auto(job, url):
    methods = [lambda: ytdl_send(job, url, "best")]
    if host_is(url, *GALLERY_SITES):
        methods.insert(0, lambda: gallery(job, url))
    elif not host_is(url, *YOUTUBE):
        methods.append(lambda: gallery(job, url))
    failures = []
    for method in methods:
        before = job.sent
        try:
            return await method()
        except Cancelled:
            raise
        except Exception as e:
            log.warning("Method failed: %s", e)
            failures.append(str(e))
            if job.sent > before:
                break
    raise RuntimeError(" | ".join(failures))


# ───────────── Jobs ─────────────
async def start_job(chat, uid, work):
    if uid in active:
        await client.send_message(chat, "Please wait for your current download to finish.")
        return
    job = active[uid] = Job(chat)
    temporary, problem = [], None
    try:
        temporary.append(await client.send_message(chat, "⏳"))
        temporary.append(await client.send_message(chat, "Downloading, please wait..."))
        async with slots:
            job.check()
            await work(job)
        if not job.sent:
            problem = "Nothing could be downloaded from this link."
        elif job.errors:
            problem = f"{len(job.errors)} item(s) could not be downloaded."
    except Cancelled:
        problem = "Download stopped."
    except Exception as e:
        log.exception("Job failed")
        problem = human_error(e)
    finally:
        active.pop(uid, None)
        job.cleanup()
        for message in temporary:
            try:
                await message.delete()
            except Exception:
                pass
    if problem:
        await client.send_message(chat, f"❌ {problem}")


# ───────────── Interface ─────────────
def button(label, action, token):
    return Button.inline(label, f"{action}|{token}".encode())


def quality_buttons(token, prefix, heights):
    videos = [button(f"🎬 {h}p" + (" HD" if h >= 720 else ""), f"{prefix}{h}", token)
              for h in heights]
    rows = [videos[i:i + 2] for i in range(0, len(videos), 2)]
    rows.append([button("🎧 M4A HQ", f"{prefix}m4a", token),
                 button("🎵 MP3 320k", f"{prefix}mp3", token)])
    return rows


async def on_message(event):
    if not event.is_private:
        return
    uid, chat, text = event.sender_id, event.chat_id, event.raw_text.strip()
    if text.startswith(("/start", "/help")):
        await event.reply("👋 Welcome!\n\nSend me a link to download video, audio or images.\n\n"
                          "📸 Instagram profile: /profile username\n⏹ Stop a download: /stop")
        return
    if text == "/stop":
        if uid in active:
            active[uid].cancel.set()
        await event.reply("Stopping..." if uid in active else "Nothing is downloading.")
        return

    profile = re.match(r"/(?:profile|dp)\s+@?([\w.]+)$", text)
    match = re.search(r"https?://\S+", text)
    if profile:
        url = f"https://www.instagram.com/{profile[1]}/"
    elif match:
        url = match[0]
    else:
        await event.reply("Please send me a valid link.")
        return
    if not await asyncio.to_thread(is_public_url, url):
        await event.reply("❌ This link is invalid.")
        return

    token = uuid.uuid4().hex[:12]
    pending[token] = (uid, url)
    while len(pending) > 2000:
        pending.pop(next(iter(pending)))

    if user := insta_username(url):
        await event.reply(f"📸 @{user}\nWhat would you like?", buttons=[
            [button("🖼 Profile picture", "ig_avatar", token)],
            [button("🎞 All reels", "ig_reels", token), button("📷 All posts", "ig_posts", token)],
            [button("⭕ Stories", "ig_stories", token), button("✨ Highlights", "ig_highlights", token)]])
        return
    if host_is(url, *GALLERY_SITES, *SOCIAL):
        await start_job(chat, uid, lambda job: auto(job, url))
        return

    youtube = host_is(url, *YOUTUBE)
    parsed = urlparse(url)
    if youtube and parsed.path.startswith(("/playlist", "/@", "/channel/", "/c/")):
        await event.reply("📃 Choose quality for the playlist:",
                          buttons=quality_buttons(token, "pl_", [360, 480, 720, 1080]))
        return

    checking = await event.reply("🔍 Checking your link...")
    probe = Job(chat)
    try:
        async with probe_slots:
            info = await asyncio.to_thread(ytdl_info, probe, url)
        found = {min(f["width"], f["height"]) for f in info.get("formats") or []
                 if f.get("width") and f.get("height")}
        title = (info.get("title") or "Media")[:200]
        if info.get("_type") == "playlist":
            await checking.edit(f"📃 {title}\nChoose quality:",
                                buttons=quality_buttons(token, "pl_", [360, 480, 720, 1080]))
        elif not youtube and len(found) < 2:
            await checking.delete()
            await start_job(chat, uid, lambda job: auto(job, url))
        else:
            heights = [h for h in (360, 480, 720, 1080) if not found or max(found) >= h]
            rows = quality_buttons(token, "v_", heights or [360])
            if youtube and "list" in parse_qs(parsed.query):
                rows.append([button("📃 Whole playlist", "plmenu", token)])
            await checking.edit(f"▶️ {title}", buttons=rows)
    except Exception as e:
        log.warning("Probe failed: %s", e)
        if youtube:
            await checking.edit(f"❌ {human_error(e)}")
        else:
            await checking.delete()
            await start_job(chat, uid, lambda job: auto(job, url))
    finally:
        probe.cleanup()


async def on_button(event):
    uid, chat = event.sender_id, event.chat_id
    action, _, token = event.data.decode().partition("|")
    owner, url = pending.get(token, (None, None))
    if owner != uid:
        await event.answer("This menu expired. Please send the link again.", alert=True)
        return
    if uid in active:
        await event.answer("Please wait for your current download to finish.", alert=True)
        return
    await event.answer()

    if action == "plmenu":
        await event.edit("📃 Choose quality for the playlist:",
                         buttons=quality_buttons(token, "pl_", [360, 480, 720, 1080]))
        return
    if action.startswith("v_"):
        work = lambda job: ytdl_send(job, url, action[2:])
    elif action.startswith("pl_"):
        work = lambda job: playlist(job, url, action[3:])
    else:
        user, kind = insta_username(url), action[3:]
        target = (f"https://www.instagram.com/stories/{user}/" if kind == "stories"
                  else f"https://www.instagram.com/{user}/{kind}/")
        work = lambda job: gallery(job, target)
    await start_job(chat, uid, work)


# ───────────── Health and startup ─────────────
async def health(reader, writer):
    try:
        request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        body = b"" if request.startswith(b"HEAD") else b"OK"
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n" + body)
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()


async def keep_alive(url):
    while True:
        await asyncio.sleep(600)
        try:
            await asyncio.to_thread(
                lambda: urllib.request.urlopen(url + "/health", timeout=20).read())
        except Exception as e:
            log.warning("Ping failed: %s", e)


async def main():
    global client
    if port := os.getenv("PORT"):
        server = await asyncio.start_server(health, "0.0.0.0", int(port))
    if url := os.getenv("RENDER_EXTERNAL_URL"):
        ping = asyncio.create_task(keep_alive(url))
    client = TelegramClient(str(DATA / "bot"), API_ID, API_HASH, flood_sleep_threshold=120)
    client.parse_mode = None
    scraper.register(client, sys.modules[__name__])     # must be registered first
    client.add_event_handler(on_message, events.NewMessage(incoming=True))
    client.add_event_handler(on_button, events.CallbackQuery())
    await client.start(bot_token=BOT_TOKEN)
    log.info("Bot is running")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
