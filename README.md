<div align="center">

<img src="https://readme-typing-svg.demolab.com?size=28&center=true&vCenter=true&width=600&lines=Telegram+Media+Downloader;Video+%E2%80%A2+Audio+%E2%80%A2+Images" alt="Telegram Media Downloader">

</div>

## Features
- YouTube 360p to 1080p, M4A, MP3 320k, playlists
- Instagram profile pictures, reels, posts, stories, highlights
- Facebook, X, TikTok and other supported sites
- Admin-only page crawler that uploads to a channel

## Setup
Copy `.env.example` to `.env`. Get the bot token from @BotFather and the API ID and hash from my.telegram.org.

**PC** (Python 3.10+, FFmpeg and Deno required)

    pip install -U -r requirements.txt
    python bot.py

**VPS**

    mkdir -p data cookies
    docker compose up -d --build

**Render**: push to GitHub, choose New → Blueprint, and add `cookies.txt` as a Secret File.
Add `https://YOUR-APP.onrender.com/health` to an uptime monitor.

## Crawler
    /scrape URL | video selector | next selector | all
    /stopscrape

Download only content you have permission to save.
