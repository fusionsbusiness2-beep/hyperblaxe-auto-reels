#!/usr/bin/env python3
"""Repost new YouTube Shorts to a Facebook Page as Reels (max 1 per run).

Only use this for videos you own or have the creator's permission to repost.
"""
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yt_dlp

# `or` (not a get() default) because unset GitHub variables arrive as "".
CHANNEL_ID = os.getenv("YT_CHANNEL_ID") or "UCXsXAnHk8lm3QSAvEWMW6bg"  # @hyperblaxe
GRAPH_VERSION = os.getenv("GRAPH_VERSION") or "v26.0"
PAGE_ID = os.getenv("FB_PAGE_ID", "")
TOKEN = os.getenv("FB_PAGE_TOKEN", "")
DRY_RUN = os.getenv("DRY_RUN", "").lower() == "true"

MIN_AGE = timedelta(minutes=60)
MAX_AGE = timedelta(hours=24)  # applied on every run, including the first
MIN_SECONDS, MAX_SECONDS = 3, 90  # Meta's Reel duration limits
MAX_ATTEMPTS = 3
DONE = {"posted", "skipped", "failed", "unconfirmed"}

STATE_FILE = Path(__file__).with_name("posted.json")
GRAPH = f"https://graph.facebook.com/{GRAPH_VERSION}"
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("autopost")


class FacebookError(Exception):
    def __init__(self, message, code=None, ambiguous=False):
        super().__init__(message)
        self.code = code
        self.ambiguous = ambiguous  # True if Facebook may have acted anyway


# ---------- state ----------
def load_state():
    if not STATE_FILE.exists():
        return {"videos": {}}
    # A corrupt file must stop the run: treating it as empty could repost videos.
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if not isinstance(state.get("videos"), dict):
        raise ValueError('posted.json must look like {"videos": {}}')
    return state


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


def mark(state, video_id, status, **extra):
    entry = state["videos"].setdefault(video_id, {})
    entry.update(status=status, updated=datetime.now(timezone.utc).isoformat(), **extra)
    save_state(state)


# ---------- YouTube ----------
def fetch_feed():
    """Return Shorts from the RSS feed. UUSH<id> is the channel's Shorts-only playlist
    (undocumented), so fall back to the normal channel feed and filter by URL."""
    base = "https://www.youtube.com/feeds/videos.xml"
    sources = [
        (f"{base}?playlist_id=UUSH{CHANNEL_ID[2:]}", True),
        (f"{base}?channel_id={CHANNEL_ID}", False),
    ]
    for url, shorts_only in sources:
        for attempt in range(1, 4):
            try:
                r = requests.get(url, timeout=30)
                r.raise_for_status()
                root = ET.fromstring(r.content)
                videos = []
                for e in root.findall("a:entry", NS):
                    link = e.find("a:link", NS).get("href", "")
                    if not shorts_only and "/shorts/" not in link:
                        continue
                    videos.append({
                        "id": e.findtext("yt:videoId", namespaces=NS),
                        "title": e.findtext("a:title", "", NS),
                        "published": datetime.fromisoformat(
                            e.findtext("a:published", namespaces=NS)),
                    })
                return videos
            except (requests.RequestException, ET.ParseError) as exc:
                log.warning("Feed attempt %d failed: %s", attempt, exc)
                time.sleep(5 * attempt)
    raise RuntimeError("Could not read the YouTube RSS feed (check the channel ID)")


def download(video_id, workdir):
    opts = {
        "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]",
        "format_sort": ["res:1080", "vcodec:h264"],
        "merge_output_format": "mp4",
        "outtmpl": str(workdir / "source.%(ext)s"),
        "noplaylist": True,
        "retries": 3,
        "socket_timeout": 30,
    }
    if os.getenv("YT_PROXY"):
        opts["proxy"] = os.environ["YT_PROXY"]
    if os.getenv("YT_COOKIES"):
        cookie_file = workdir / "cookies.txt"
        cookie_file.write_text(os.environ["YT_COOKIES"], encoding="utf-8")
        opts["cookiefile"] = str(cookie_file)
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([f"https://www.youtube.com/shorts/{video_id}"])
    path = workdir / "source.mp4"
    if not path.exists():
        raise RuntimeError("yt-dlp finished but produced no MP4")
    return path


def duration_of(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True, timeout=60)
    return float(out.stdout.strip())


def normalize(src, dst):
    """Re-encode to Meta's Reel specs: 1080x1920, H.264, 30 fps, AAC 48 kHz."""
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
         "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,"
                "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30",
         "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
         "-g", "60", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
         "-movflags", "+faststart", str(dst)],
        check=True, timeout=600)


# ---------- Facebook ----------
def fb_request(method, url, **kwargs):
    """Call Meta and raise FacebookError. The token goes in a header, never the URL."""
    headers = {"Authorization": f"OAuth {TOKEN}", **kwargs.pop("headers", {})}
    try:
        r = requests.request(method, url, headers=headers, timeout=(30, 300), **kwargs)
        body = r.json()
    except (requests.RequestException, ValueError) as exc:
        raise FacebookError(f"Network/response error: {exc}", ambiguous=True) from exc
    if not r.ok or "error" in body:
        err = body.get("error") or body.get("debug_info") or body
        code = err.get("code") if isinstance(err, dict) else None
        raise FacebookError(f"HTTP {r.status_code}: {err}", code, r.status_code >= 500)
    return body


def upload_reel(path):
    start = fb_request("POST", f"{GRAPH}/{PAGE_ID}/video_reels",
                       data={"upload_phase": "start"})
    reel_id, upload_url = start["video_id"], start["upload_url"]
    log.info("Uploading to reel %s", reel_id)
    with path.open("rb") as fh:
        result = fb_request("POST", upload_url, data=fh, headers={
            "offset": "0",
            "file_size": str(path.stat().st_size),
            "Content-Type": "application/octet-stream",
        })
    if not result.get("success"):
        raise FacebookError(f"Upload not accepted: {result}")
    return reel_id


def finish_reel(reel_id, description):
    result = fb_request("POST", f"{GRAPH}/{PAGE_ID}/video_reels", data={
        "upload_phase": "finish",
        "video_id": reel_id,
        "video_state": "PUBLISHED",
        "description": description,
    })
    if not result.get("success"):
        raise FacebookError(f"Publish not accepted: {result}", ambiguous=True)


def wait_for_publish(reel_id):
    """Return 'posted', 'unconfirmed' (still processing) or raise if processing failed."""
    for _ in range(20):  # about 5 minutes
        time.sleep(15)
        try:
            status = fb_request("GET", f"{GRAPH}/{reel_id}",
                                params={"fields": "status"}).get("status", {})
        except FacebookError as exc:
            log.warning("Status check failed: %s", exc)
            continue
        if status.get("publishing_phase", {}).get("status") == "complete":
            return "posted"
        processing = status.get("processing_phase", {})
        if status.get("video_status") == "error" or processing.get("status") == "error":
            raise FacebookError(f"Processing failed: {status}")
    return "unconfirmed"


# ---------- main ----------
def pick_candidates(videos, state, now):
    ready = []
    for v in videos:
        entry = state["videos"].get(v["id"], {})
        age = now - v["published"]
        if entry.get("status") in DONE or age < MIN_AGE:
            continue
        if age > MAX_AGE:
            mark(state, v["id"], "skipped", reason="older than 24h")
            continue
        ready.append(v)
    # Fewest failures first (one bad video can't block the queue), then oldest.
    return sorted(ready, key=lambda v: (
        state["videos"].get(v["id"], {}).get("attempts", 0), v["published"]))


def process(video, state):
    """Return True if a post was attempted (ends the run), False if skipped."""
    vid = video["id"]
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        source = download(vid, workdir)
        seconds = duration_of(source)
        if not MIN_SECONDS <= seconds <= MAX_SECONDS:
            log.info("Skipping %s: %.1fs is outside Reel limits", vid, seconds)
            mark(state, vid, "skipped", reason=f"duration {seconds:.1f}s")
            return False
        final = workdir / "reel.mp4"
        normalize(source, final)
        if DRY_RUN:
            log.info("DRY RUN: %s downloaded and converted, not posting", vid)
            return True

        description = (f"{video['title']}\n\nOriginal by @Hyperblaxe on YouTube: "
                       f"https://youtube.com/shorts/{vid}")
        reel_id = upload_reel(final)
        try:
            finish_reel(reel_id, description)
        except FacebookError as exc:
            if exc.ambiguous:  # may be live already, so never retry
                mark(state, vid, "unconfirmed", reel_id=reel_id)
            raise
        # Record before polling, so a killed job still won't repost.
        mark(state, vid, "unconfirmed", reel_id=reel_id)
        try:
            outcome = wait_for_publish(reel_id)
        except FacebookError:
            mark(state, vid, "retry")
            raise
        mark(state, vid, outcome)
        log.info("Reel %s for video %s: %s", reel_id, vid, outcome)
    return True


def main():
    if not DRY_RUN and not (PAGE_ID and TOKEN):
        log.error("FB_PAGE_ID and FB_PAGE_TOKEN secrets are required")
        return 1
    state = load_state()
    candidates = pick_candidates(fetch_feed(), state, datetime.now(timezone.utc))
    if not candidates:
        log.info("Nothing to post")
        return 0

    for video in candidates:
        vid = video["id"]
        log.info("Processing %s: %s", vid, video["title"])
        try:
            if process(video, state):
                return 0  # rate limit: one Reel per run
        except Exception as exc:  # one place to log and record every failure
            log.error("Failed on %s: %s", vid, exc)
            if "not a bot" in str(exc):
                log.error("YouTube blocked this runner. See setup step on YT_COOKIES.")
            elif isinstance(exc, FacebookError):
                if exc.code in (10, 190, 200):
                    log.error("Token or permission problem. Recreate FB_PAGE_TOKEN.")
                elif state["videos"].get(vid, {}).get("status") != "unconfirmed":
                    attempts = state["videos"].get(vid, {}).get("attempts", 0) + 1
                    mark(state, vid, "failed" if attempts >= MAX_ATTEMPTS else "retry",
                         attempts=attempts)
            return 1  # red run, so GitHub emails you
    return 0


if __name__ == "__main__":
    sys.exit(main())
