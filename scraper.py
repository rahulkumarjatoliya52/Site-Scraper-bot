import asyncio, logging, os, sqlite3, urllib.error, urllib.request
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
from telethon import events

log = logging.getLogger("scraper")
AGENT = "MediaBot-Crawler"


def register(client, app):
    channel = int(os.getenv("SCRAPE_CHANNEL_ID") or 0)
    delay = float(os.getenv("SCRAPE_DELAY") or 5)
    store = sqlite3.connect(str(Path(app.DATA) / "scraper.db"), isolation_level=None)
    store.execute("CREATE TABLE IF NOT EXISTS done (channel INTEGER, url TEXT, "
                  "PRIMARY KEY (channel, url))")
    state = {"job": None, "task": None}

    class SafeRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not app.is_public_url(newurl):
                raise ValueError("Blocked redirect")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(SafeRedirect)

    def fetch(url):
        if not app.is_public_url(url):
            raise ValueError("Blocked URL")
        request = urllib.request.Request(url, headers={"User-Agent": AGENT})
        with opener.open(request, timeout=30) as response:
            return response.read(3_000_000).decode(errors="replace"), response.geturl()

    def allowed(url, cache):
        root = "{0.scheme}://{0.netloc}".format(urlparse(url))
        if root not in cache:
            rules = RobotFileParser()
            try:
                rules.parse(fetch(root + "/robots.txt")[0].splitlines())
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    rules.disallow_all = True
                elif 400 <= e.code < 500:
                    rules.allow_all = True
                else:
                    raise
            cache[root] = rules
        return cache[root].can_fetch(AGENT, url)

    def read_page(url, video_selector, next_selector):
        html, final = fetch(url)
        soup = BeautifulSoup(html, "html.parser")

        def full(tag):
            return urldefrag(urljoin(final, tag["href"]))[0]

        links = [full(a) for a in soup.select(video_selector) if a.get("href")]
        following = soup.select_one(next_selector)
        return (list(dict.fromkeys(links)),
                full(following) if following and following.get("href") else None)

    async def crawl(job, status, page, video_selector, next_selector, limit):
        sent = skipped = failed = number = 0
        visited, rules, result = set(), {}, "✅ Finished"

        async def report(title):
            try:
                await status.edit(f"{title}\nPage: {number}\nUploaded: {sent}\n"
                                  f"Already done: {skipped}\nFailed: {failed}")
            except Exception:
                pass

        try:
            while page and page not in visited and number < limit:
                job.check()
                visited.add(page)
                number += 1
                if not await asyncio.to_thread(allowed, page, rules):
                    result = "❌ robots.txt does not allow this page"
                    break
                links, page = await asyncio.to_thread(
                    read_page, page, video_selector, next_selector)
                if not links:
                    result = "⚠️ No videos matched. Check the video selector."
                    break
                for link in links:
                    job.check()
                    if store.execute("SELECT 1 FROM done WHERE channel=? AND url=?",
                                     (channel, link)).fetchone():
                        skipped += 1
                        continue
                    try:
                        if not await asyncio.to_thread(allowed, link, rules):
                            raise RuntimeError("Disallowed by robots.txt")
                        if not await asyncio.to_thread(app.is_public_url, link):
                            raise RuntimeError("Blocked URL")
                        async with app.slots:
                            await app.ytdl_send(job, link, "best")
                        store.execute("INSERT OR IGNORE INTO done VALUES (?, ?)", (channel, link))
                        sent += 1
                    except app.Cancelled:
                        raise
                    except Exception as e:
                        failed += 1
                        log.warning("Failed %s: %s", link, e)
                    await report("⏳ Scraping...")
                    await asyncio.sleep(delay)
        except app.Cancelled:
            result = "🛑 Stopped"
        except Exception as e:
            log.exception("Crawl failed")
            result = f"❌ {app.human_error(e)}"
        finally:
            job.cleanup()
            state["job"] = None
        await report(result)

    async def command(event):
        if not event.is_private or event.sender_id not in app.ADMINS:
            raise events.StopPropagation
        if event.raw_text.startswith("/stopscrape"):
            if state["job"]:
                state["job"].cancel.set()
            await event.reply("Stopping..." if state["job"] else "Nothing is running.")
        elif state["job"]:
            await event.reply("A crawl is already running. Send /stopscrape first.")
        elif not channel:
            await event.reply("Set SCRAPE_CHANNEL_ID first.")
        else:
            try:
                body = event.raw_text.split(maxsplit=1)[1]
                url, video, following, pages = [x.strip() for x in body.split("|")]
                limit = 1_000_000 if pages.lower() == "all" else max(1, int(pages))
            except (IndexError, ValueError):
                await event.reply("Use:\n/scrape URL | video selector | next selector | all")
                raise events.StopPropagation
            job = state["job"] = app.Job(channel, generic=True)
            status = await event.reply("⏳ Scraping...")
            state["task"] = asyncio.create_task(
                crawl(job, status, url, video, following, limit))
        raise events.StopPropagation

    client.add_event_handler(
        command, events.NewMessage(incoming=True, pattern=r"^/(scrape|stopscrape)\b"))
