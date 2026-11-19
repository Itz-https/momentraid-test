"""MomentRaid Live — a self-hosted livestream watcher and Shorts generator.

Run locally with: python app.py
Requires FFmpeg. Automatic recording is ONLY for streams you have rights to capture.
The server is loopback-only by default and intentionally has no public auth.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

from engine import ProcessingError, ffprobe_duration, make_highlights, render_short
from montage import make_montage
from ai_editor import make_ai_story_reel
from live_engine import (watch_closed_segments, render_live_window, DEFAULT_SEGMENT_SECONDS)

ROOT = Path(__file__).parent.resolve()
load_dotenv(ROOT / ".env")
DATA = Path(os.getenv("MOMENTRAID_DATA_DIR", str(ROOT / "data"))).resolve()
DATA.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA / "momentraid.sqlite3"
CHUNKS = DATA / "recordings"
UPLOADS = DATA / "uploads"
CLIPS = DATA / "clips"
for folder in (CHUNKS, UPLOADS, CLIPS):
    folder.mkdir(parents=True, exist_ok=True)
INDEX = ROOT / "index.html"
YT_KEY = os.getenv("YOUTUBE_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
TWITCH_ID = os.getenv("TWITCH_CLIENT_ID", "")
TWITCH_SECRET = os.getenv("TWITCH_CLIENT_SECRET", "")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
CLIP_COUNT = min(max(int(os.getenv("CLIPS_PER_STREAM", "5")), 1), 12)
# Live is opt-in for sending recorded stream windows to Gemini. A separate
# per-creator permission is required and the default AI-call cap limits quota.
LIVE_AI_MAX_WINDOWS = min(100, max(0, int(os.getenv("LIVE_AI_MAX_WINDOWS", "8"))))
LIVE_SEGMENT_SECONDS = min(600, max(30, int(os.getenv("LIVE_SEGMENT_SECONDS", str(DEFAULT_SEGMENT_SECONDS)))))
ENABLE_CAPTIONS = os.getenv("ENABLE_CAPTIONS", "false").lower() in ("true", "1", "yes")
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024 * 2  # 2 GiB
UPLOAD_PARTS = DATA / "upload_parts"
UPLOAD_PARTS.mkdir(parents=True, exist_ok=True)
CHUNK_SIZE_LIMIT = 1024 * 1024  # Smaller pieces avoid Codespaces proxy 413
check_lock = threading.Lock()
stop_event = threading.Event()
twitch_token = {"value": "", "expires": 0}

# In-process cancellation registry. Only processes launched for a specific
# recorder job are terminated; never use broad process-name killing.
control_lock = threading.RLock()
cancel_events: dict[str, threading.Event] = {}
recorder_processes: dict[str, list[subprocess.Popen]] = {}


def cancel_event_for(job_id: str) -> threading.Event:
    with control_lock:
        return cancel_events.setdefault(job_id, threading.Event())


def cancelled(job_id: str) -> bool:
    return cancel_event_for(job_id).is_set()


def check_not_cancelled(job_id: str) -> None:
    if cancelled(job_id):
        raise JobStopped("Stopped by user")


class JobStopped(Exception):
    pass


def register_recorder_process(job_id: str, process: subprocess.Popen) -> None:
    with control_lock:
        recorder_processes.setdefault(job_id, []).append(process)
        must_stop = cancel_event_for(job_id).is_set()
    if must_stop and process.poll() is None:
        try:
            process.terminate()
        except OSError:
            pass


def request_job_stop(job_id: str) -> None:
    with control_lock:
        cancel_event_for(job_id).set()
        processes = list(recorder_processes.get(job_id, ()))
    for process in processes:
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass


def finish_stopped_job(job_id: str) -> None:
    modify("UPDATE jobs SET status='cancelled', ended=?,error='Stopped by user' WHERE id=?",
           (utcnow(), job_id))


def save_clip_if_running(job_id: str, item: dict) -> bool:
    if cancelled(job_id):
        return False
    clip_id = uuid.uuid4().hex[:16]
    # Use the same SQLite writer transaction as job stopping; no clip is
    # published after the stop status has been committed.
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        status = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if cancelled(job_id) or not status or status[0] in ("stopping", "cancelled"):
            return False
        db.execute("INSERT INTO clips(id,job_id,path,start,duration,score,created) VALUES(?,?,?,?,?,?,?)",
                   (clip_id, job_id, item["path"], item["start"], item["length"], item["score"], utcnow()))
    return True


def stop_live_jobs_for_channel(channel_id: str) -> None:
    jobs = select("SELECT id FROM jobs WHERE channel_id=? AND status IN ('queued','recording','processing','analyzing','scanning','stopping')",
                  (channel_id,))
    for job in jobs:
        request_job_stop(job["id"])
        modify("UPDATE jobs SET status='stopping' WHERE id=? AND status NOT IN ('done','failed','interrupted','cancelled')",
               (job["id"],))


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def connect():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    return db


def setup_db():
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS channels (
            id TEXT PRIMARY KEY, platform TEXT NOT NULL, handle TEXT NOT NULL,
            channel_id TEXT DEFAULT '', active INTEGER DEFAULT 1, rights INTEGER NOT NULL,
            last_checked TEXT DEFAULT '', status TEXT DEFAULT 'waiting',
            error TEXT DEFAULT '', last_live_id TEXT DEFAULT '', next_check REAL DEFAULT 0,
            UNIQUE(platform, handle))""")
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, channel_id TEXT, creator TEXT NOT NULL,
            platform TEXT NOT NULL, stream_id TEXT DEFAULT '',
            stream_url TEXT DEFAULT '', title TEXT DEFAULT '',
            status TEXT NOT NULL, started TEXT, ended TEXT, error TEXT DEFAULT '',
            recording TEXT DEFAULT '')""")
        db.execute("""CREATE TABLE IF NOT EXISTS clips (
            id TEXT PRIMARY KEY, job_id TEXT NOT NULL, path TEXT NOT NULL,
            start REAL DEFAULT 0, duration REAL DEFAULT 0, score REAL DEFAULT 0,
            created TEXT NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS clips_job ON clips(job_id)")
        # Upgrade older Codespaces databases without deleting existing creators.
        columns = {column[1] for column in db.execute("PRAGMA table_info(channels)")}
        if "ai_consent" not in columns:
            db.execute("ALTER TABLE channels ADD COLUMN ai_consent INTEGER NOT NULL DEFAULT 0")
        # A restart interrupts in-progress work: show this rather than leaving a fake running state.
        db.execute("UPDATE jobs SET status='interrupted', error='App stopped or restarted while this job was running' WHERE status IN ('recording','processing','queued','analyzing','scanning','stopping')")


def select(sql, params=()):
    with connect() as db:
        return [dict(row) for row in db.execute(sql, params).fetchall()]


def modify(sql, params=()):
    with connect() as db:
        return db.execute(sql, params).rowcount


def notification(message: str):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      json={"chat_id": TELEGRAM_CHAT, "text": message[:3900]}, timeout=10)
    except requests.RequestException:
        pass


def parse_creator(platform: str, raw: str):
    raw = raw.strip()
    if not raw:
        raise ValueError("Paste a creator handle or channel URL")
    path = raw
    if raw.startswith(("https://", "http://")):
        parts = urlsplit(raw)
        domain = (parts.hostname or "").lower()
        if platform == "youtube" and domain not in ("youtube.com", "www.youtube.com", "m.youtube.com"):
            raise ValueError("Enter a youtube.com channel URL")
        if platform == "twitch" and domain not in ("twitch.tv", "www.twitch.tv"):
            raise ValueError("Enter a twitch.tv channel URL")
        path = parts.path
    if platform == "youtube":
        path = path.strip("/")
        if path.startswith("@"):
            path = path.split("/")[0]
        if path.startswith("channel/"):
            path = path[8:].split("/")[0]
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", path):
            return path
        if re.fullmatch(r"@[A-Za-z0-9._-]{3,30}", path):
            return path
        raise ValueError("Use @creator or youtube.com/channel/UC... (not a video URL)")
    if platform == "twitch":
        handle = path.strip("/").split("/")[0].lower()
        if re.fullmatch(r"[a-z0-9_]{3,25}", handle):
            return handle
        raise ValueError("Use a valid Twitch username or channel URL")
    raise ValueError("Only YouTube and Twitch monitoring are supported in v1")


def json_get(url, *, params, headers=None):
    response = requests.get(url, params=params, headers=headers, timeout=20)
    if response.status_code != 200:
        details = response.text[:220]
        raise RuntimeError(f"Platform API {response.status_code}: {details}")
    return response.json()


def youtube_live(channel: dict):
    if not YT_KEY:
        raise RuntimeError("Add YOUTUBE_API_KEY to .env first")
    cid = channel["channel_id"]
    if not cid:
        handle = channel["handle"]
        if handle.startswith("UC"):
            cid = handle
        else:
            response = json_get("https://www.googleapis.com/youtube/v3/channels", params={
                "part": "id", "forHandle": handle, "key": YT_KEY,
            })
            items = response.get("items", [])
            if not items:
                raise RuntimeError(f"Could not find YouTube handle {handle}")
            cid = items[0]["id"]
        modify("UPDATE channels SET channel_id=? WHERE id=?", (cid, channel["id"]))
    # search.list uses the separate Search Queries quota (default 100 calls/day).
    data = json_get("https://www.googleapis.com/youtube/v3/search", params={
        "part": "snippet", "channelId": cid, "eventType": "live",
        "type": "video", "maxResults": 5, "key": YT_KEY,
    })
    for item in data.get("items", []):
        video_id = item.get("id", {}).get("videoId")
        if video_id:
            return {"id": video_id, "url": f"https://www.youtube.com/watch?v={video_id}",
                    "title": item.get("snippet", {}).get("title", "YouTube live")}
    return None


def twitch_access_token():
    if not (TWITCH_ID and TWITCH_SECRET):
        raise RuntimeError("Add TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET to .env first")
    if twitch_token["value"] and time.time() < twitch_token["expires"]:
        return twitch_token["value"]
    response = requests.post("https://id.twitch.tv/oauth2/token", params={
        "client_id": TWITCH_ID, "client_secret": TWITCH_SECRET,
        "grant_type": "client_credentials",
    }, timeout=20)
    response.raise_for_status()
    result = response.json()
    twitch_token["value"] = result["access_token"]
    twitch_token["expires"] = time.time() + max(60, result.get("expires_in", 3600) - 300)
    return twitch_token["value"]


def twitch_live(channel: dict):
    token = twitch_access_token()
    data = json_get("https://api.twitch.tv/helix/streams",
                    params={"user_login": channel["handle"]},
                    headers={"Client-Id": TWITCH_ID, "Authorization": f"Bearer {token}"})
    streams = data.get("data", [])
    if not streams:
        return None
    s = streams[0]
    return {"id": str(s["id"]), "url": f"https://www.twitch.tv/{channel['handle']}",
            "title": s.get("title", "Twitch live")}


def check_channel(channel: dict):
    platform = channel["platform"]
    return youtube_live(channel) if platform == "youtube" else twitch_live(channel)


def safe_process_job(job_id: str, video: Path, creator: str,
                     layout: str = "blur", focus: float = 50, headline: str = "LIVE HIGHLIGHT"):
    if cancelled(job_id):
        finish_stopped_job(job_id)
        return
    modify("UPDATE jobs SET status='processing', recording=? WHERE id=? AND status NOT IN ('stopping','cancelled')",
           (str(video), job_id))
    def on_clip(item):
        if save_clip_if_running(job_id, item):
            notification(f"✂️ MomentRaid: a Short is ready for {creator}. Open your dashboard.")
    try:
        check_not_cancelled(job_id)
        make_highlights(video, CLIPS / job_id, creator, count=CLIP_COUNT,
                        subtitles=ENABLE_CAPTIONS, on_clip=on_clip, layout=layout,
                        focus=focus, headline=headline)
        check_not_cancelled(job_id)
        modify("UPDATE jobs SET status='done', ended=? WHERE id=? AND status!='stopping'",
               (utcnow(), job_id))
    except Exception as exc:
        if cancelled(job_id):
            finish_stopped_job(job_id)
        else:
            modify("UPDATE jobs SET status='failed', error=?, ended=? WHERE id=?",
                   (str(exc)[:1500], utcnow(), job_id))
    finally:
        if cancelled(job_id):
            finish_stopped_job(job_id)


def safe_process_montage_job(job_id: str, video: Path, creator: str,
                             layout: str = "auto", focus: float = 50,
                             headline: str = "BEST GAMING MOMENTS"):
    if cancelled(job_id):
        finish_stopped_job(job_id)
        return
    modify("UPDATE jobs SET status='processing', recording=? WHERE id=? AND status NOT IN ('stopping','cancelled')",
           (str(video), job_id))
    def on_clip(item):
        if save_clip_if_running(job_id, item):
            notification(f"MomentRaid montage ready for {creator}.")
    try:
        check_not_cancelled(job_id)
        make_montage(video, CLIPS / job_id, creator, layout=layout, focus=focus,
                     headline=headline, subtitles=ENABLE_CAPTIONS, on_clip=on_clip)
        check_not_cancelled(job_id)
        modify("UPDATE jobs SET status='done', ended=? WHERE id=? AND status!='stopping'",
               (utcnow(), job_id))
    except Exception as exc:
        if cancelled(job_id):
            finish_stopped_job(job_id)
        else:
            modify("UPDATE jobs SET status='failed', error=?, ended=? WHERE id=?",
                   (str(exc)[:1500], utcnow(), job_id))
    finally:
        if cancelled(job_id):
            finish_stopped_job(job_id)


def safe_process_ai_job(job_id: str, video: Path, creator: str,
                        layout: str = "auto", focus: float = 50,
                        headline: str = "COMPLETE GAMING HIGHLIGHTS"):
    if cancelled(job_id):
        finish_stopped_job(job_id)
        return
    modify("UPDATE jobs SET status='analyzing', recording=? WHERE id=? AND status NOT IN ('stopping','cancelled')",
           (str(video), job_id))
    def on_clip(item):
        if save_clip_if_running(job_id, item):
            notification(f"MomentRaid AI Story Reel is ready for {creator}.")
    def on_progress(status):
        if not cancelled(job_id):
            modify("UPDATE jobs SET status=? WHERE id=? AND status NOT IN ('stopping','cancelled')",
                   (status, job_id))
    try:
        check_not_cancelled(job_id)
        make_ai_story_reel(video, CLIPS / job_id, creator, GEMINI_API_KEY,
                           layout=layout, focus=focus, headline=headline,
                           subtitles=ENABLE_CAPTIONS, on_clip=on_clip, on_progress=on_progress)
        check_not_cancelled(job_id)
        modify("UPDATE jobs SET status='done', ended=? WHERE id=? AND status!='stopping'",
               (utcnow(), job_id))
    except Exception as exc:
        if cancelled(job_id):
            finish_stopped_job(job_id)
        else:
            modify("UPDATE jobs SET status='failed', error=?, ended=? WHERE id=?",
                   (str(exc).replace(GEMINI_API_KEY, "[redacted]")[:1500], utcnow(), job_id))
    finally:
        if cancelled(job_id):
            finish_stopped_job(job_id)


def safe_process_manual_job(job_id: str, video: Path, creator: str, start: float, end: float,
                            layout: str = "blur", focus: float = 50,
                            headline: str = "YOUR SELECTED MOMENT"):
    if cancelled(job_id):
        finish_stopped_job(job_id)
        return
    modify("UPDATE jobs SET status='processing' WHERE id=? AND status NOT IN ('stopping','cancelled')",
           (job_id,))
    destination = CLIPS / job_id / "manual_short.mp4"
    try:
        check_not_cancelled(job_id)
        render_short(video, destination, start, end - start, creator, headline,
                     subtitles=ENABLE_CAPTIONS, layout=layout, focus=focus)
        check_not_cancelled(job_id)
        if save_clip_if_running(job_id, {"path": str(destination), "start": start,
                                         "length": end-start, "score": 0}):
            notification(f"✂️ MomentRaid: your custom Short is ready for {creator}.")
        check_not_cancelled(job_id)
        modify("UPDATE jobs SET status='done', ended=? WHERE id=? AND status!='stopping'",
               (utcnow(), job_id))
    except Exception as exc:
        if cancelled(job_id):
            finish_stopped_job(job_id)
        else:
            modify("UPDATE jobs SET status='failed', error=?, ended=? WHERE id=?",
                   (str(exc)[:1500], utcnow(), job_id))
    finally:
        if cancelled(job_id):
            finish_stopped_job(job_id)


def merge_segments(parts: list[Path], target: Path):
    if len(parts) == 1:
        shutil.move(str(parts[0]), str(target))
        return
    listing = target.parent / "parts.txt"
    # segment paths are generated by us; quoting here is still explicit.
    listing.write_text("".join(f"file '{part.name}'\n" for part in parts), encoding="utf-8")
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "concat", "-safe", "0",
        "-i", str(listing), "-c", "copy", str(target),
    ], capture_output=True, text=True, timeout=7200, cwd=target.parent)
    listing.unlink(missing_ok=True)
    if result.returncode or not target.exists() or target.stat().st_size < 1000:
        target.unlink(missing_ok=True)
        raise ProcessingError("Could not merge recorded parts. Individual segments are saved. "
                              + result.stderr[-250:])
    for part in parts:
        part.unlink(missing_ok=True)


def record_job(job_id: str, stream_url: str, creator: str, ai_allowed: bool = False):
    """Capture authorized live footage while analyzing finalized 2-minute chunks.

    The stream recorder and live highlight worker are independent: network
    delays, AI overload and slow renders must never block stream capture.
    Live AI requires explicit per-creator consent and has a per-stream cap.
    """
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        modify("UPDATE jobs SET status='failed', error='FFmpeg/ffprobe not found' WHERE id=?", (job_id,))
        return
    folder = CHUNKS / job_id
    folder.mkdir(parents=True, exist_ok=True)
    log_path = folder / "recorder.log"
    live_log = folder / "live_processing.log"
    proc_stream = None
    proc_ffmpeg = None
    writer_done = threading.Event()
    job_stop = cancel_event_for(job_id)
    worker = None
    live_clips = [0]
    log_lock = threading.Lock()

    def log_issue(message):
        safe = str(message).replace(GEMINI_API_KEY, "[redacted]") if GEMINI_API_KEY else str(message)
        with log_lock:
            with live_log.open("a", encoding="utf-8") as handle:
                handle.write(f"{utcnow()} {safe[:650]}\n")

    def add_live_clip(item):
        if save_clip_if_running(job_id, item):
            live_clips[0] += 1
            notification(f"✂️ MomentRaid: a live highlight is ready for {creator}.")

    def process_window(files, primary_count, index, stream_offset):
        check_not_cancelled(job_id)
        if ai_allowed and index // 2 >= LIVE_AI_MAX_WINDOWS:
            if index // 2 == LIVE_AI_MAX_WINDOWS:
                log_issue(f"Live Gemini cap of {LIVE_AI_MAX_WINDOWS} calls reached; capture continues; AI highlights paused.")
            return
        render_live_window(files, primary_count, index, stream_offset,
                           CLIPS / job_id, creator,
                           ai_key=GEMINI_API_KEY if ai_allowed else "",
                           subtitles=ENABLE_CAPTIONS, on_clip=add_live_clip)

    try:
        check_not_cancelled(job_id)
        with log_path.open("wb") as log:
            proc_stream = subprocess.Popen([
                sys.executable, "-m", "streamlink", "--stdout", stream_url, "best",
            ], stdout=subprocess.PIPE, stderr=log)
            register_recorder_process(job_id, proc_stream)
            check_not_cancelled(job_id)
            proc_ffmpeg = subprocess.Popen([
                "ffmpeg", "-nostdin", "-hide_banner", "-v", "warning", "-i", "pipe:0",
                "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", "segment",
                "-segment_time", str(LIVE_SEGMENT_SECONDS), "-reset_timestamps", "1",
                str(folder / "part_%04d.mkv"),
            ], stdin=proc_stream.stdout, stderr=log)
            proc_stream.stdout.close()
            register_recorder_process(job_id, proc_ffmpeg)
            check_not_cancelled(job_id)
            worker = threading.Thread(target=watch_closed_segments,
                                      args=(folder, writer_done, process_window),
                                      kwargs={"stop": job_stop, "on_error": log_issue},
                                      daemon=True, name=f"live-highlights-{job_id}")
            worker.start()
            proc_ffmpeg.wait()
            check_not_cancelled(job_id)
            if proc_stream.poll() is None:
                proc_stream.terminate()
                try:
                    proc_stream.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc_stream.kill()
                    proc_stream.wait()
        # The last segment becomes safe to read only after the recorder ends.
        writer_done.set()
        if worker is not None:
            worker.join()
        check_not_cancelled(job_id)
        parts = [p for p in sorted(folder.glob("part_*.mkv")) if p.stat().st_size > 1000]
        if not parts:
            tail = log_path.read_text(errors="ignore")[-750:]
            raise ProcessingError("No playable recording produced. Platform access may be restricted. " + tail)
        target = folder / "full_stream.mkv"
        merge_segments(parts, target)
        check_not_cancelled(job_id)
        if live_clips[0]:
            modify("UPDATE jobs SET status='done',ended=?,recording=? WHERE id=?",
                   (utcnow(), str(target), job_id))
            notification(f"✅ {creator}'s livestream ended; {live_clips[0]} live Shorts available.")
        elif ai_allowed:
            # Do not pretend an offline guess was AI-verified.
            modify("UPDATE jobs SET status='done',ended=?,recording=?,error=? WHERE id=?",
                   (utcnow(), str(target), "No completed AI highlights. See data/recordings/<job>/live_processing.log", job_id))
        else:
            # Maintain the original audio-based fallback if no live highlight was found.
            safe_process_job(job_id, target, creator)
    except Exception as exc:
        if cancelled(job_id):
            finish_stopped_job(job_id)
        else:
            log_issue(str(exc))
            modify("UPDATE jobs SET status='failed', ended=?, error=? WHERE id=?",
                   (utcnow(), str(exc)[:1500], job_id))
    finally:
        writer_done.set()
        for proc in (proc_ffmpeg, proc_stream):
            if proc is not None and proc.poll() is None:
                proc.terminate()
        with control_lock:
            recorder_processes.pop(job_id, None)
        if cancelled(job_id):
            finish_stopped_job(job_id)


def run_channel_check(channel: dict):
    cadence = 20 * 60 if channel["platform"] == "youtube" else 120
    modify("UPDATE channels SET next_check=?,last_checked=? WHERE id=?",
           (time.time() + cadence, utcnow(), channel["id"]))
    try:
        live = check_channel(channel)
        if live is None:
            modify("UPDATE channels SET status='offline', error='' WHERE id=?", (channel["id"],))
            return
        modify("UPDATE channels SET status='live', error='' WHERE id=? AND active=1", (channel["id"],))
        if channel["last_live_id"] == live["id"]:
            return
        # Never re-record a live stream already seen (including if a prior attempt failed).
        job_id = uuid.uuid4().hex[:16]
        with connect() as db:
            changed = db.execute("UPDATE channels SET last_live_id=? WHERE id=? AND last_live_id=? AND active=1",
                                 (live["id"], channel["id"], channel["last_live_id"])).rowcount
            if not changed:
                return
            db.execute("""INSERT INTO jobs(id,channel_id,creator,platform,stream_id,stream_url,title,status,started)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (job_id, channel["id"], channel["handle"], channel["platform"],
                 live["id"], live["url"], live["title"], "recording", utcnow()))
        notification(f"🔴 MomentRaid detected {channel['handle']} live: {live['title']}\nRecording attempt started.")
        threading.Thread(target=record_job, args=(job_id, live["url"], channel["handle"], bool(channel.get("ai_consent"))),
                         daemon=True, name=f"record-{job_id}").start()
    except Exception as exc:
        modify("UPDATE channels SET status='error', error=? WHERE id=?",
               (str(exc)[:500], channel["id"]))


def watcher():
    while not stop_event.is_set():
        channels = select("SELECT * FROM channels WHERE active=1 AND next_check <= ?", (time.time(),))
        for channel in channels:
            # Only one automatic poll checks a given channel at a time.
            with check_lock:
                run_channel_check(channel)
        stop_event.wait(15)


@asynccontextmanager
async def lifespan(_app):
    setup_db()
    stop_event.clear()
    worker = threading.Thread(target=watcher, daemon=True, name="channel-watcher")
    worker.start()
    yield
    stop_event.set()
    worker.join(timeout=3)


app = FastAPI(title="MomentRaid Live", docs_url="/api/docs", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
def index():
    return INDEX.read_text(encoding="utf-8")


@app.get("/api/overview")
def overview():
    return {
        "channels": select("SELECT * FROM channels ORDER BY rowid DESC"),
        "jobs": select("SELECT * FROM jobs ORDER BY rowid DESC LIMIT 25"),
        "clips": select("SELECT clips.id,clips.job_id,clips.start,clips.duration,clips.score,clips.created,jobs.creator, CASE WHEN clips.path LIKE '%ai_story_reel.mp4' THEN 2 WHEN clips.path LIKE '%highlight_montage.mp4' THEN 1 ELSE 0 END AS montage FROM clips JOIN jobs ON clips.job_id=jobs.id ORDER BY clips.rowid DESC LIMIT 50"),
        "config": {"youtube": bool(YT_KEY), "twitch": bool(TWITCH_ID and TWITCH_SECRET),
                   "telegram": bool(TELEGRAM_TOKEN and TELEGRAM_CHAT),
                   "captions": ENABLE_CAPTIONS, "gemini": bool(GEMINI_API_KEY), "ffmpeg": bool(shutil.which("ffmpeg")),
                   "interval_youtube_minutes": 20, "interval_twitch_seconds": 120,
                   "live_segment_seconds": LIVE_SEGMENT_SECONDS,
                   "live_ai_max_windows": LIVE_AI_MAX_WINDOWS},
    }


@app.post("/api/demo/live")
def demo_live_from_saved_upload():
    """Demo real incremental live-chunk processing with an owned prior upload.

    No external stream, platform request, or Gemini call is made.
    """
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise HTTPException(503, "FFmpeg is required for the live demo")
    source = None
    name = ""
    for job in select("SELECT recording,title FROM jobs WHERE platform='upload' AND status='done' ORDER BY rowid DESC LIMIT 35"):
        candidate = Path(job["recording"] or "").resolve()
        if not candidate.is_relative_to(UPLOADS.resolve()) or not candidate.is_file():
            continue
        try:
            if ffprobe_duration(candidate) >= 40:
                source = candidate
                name = (job["title"] or candidate.name)[:70]
                break
        except (ProcessingError, OSError, ValueError):
            continue
    if source is None:
        raise HTTPException(400, "First upload an authorized gameplay video of at least 40 seconds in Instant Short Maker.")
    job_id = uuid.uuid4().hex[:16]
    with connect() as db:
        db.execute("""INSERT INTO jobs(id,creator,platform,stream_id,title,status,started,recording)
                      VALUES(?,?,'demo','local-replay',?,'recording',?,?)""",
                   (job_id, "LOCAL DEMO", f"Simulated live: {name}", utcnow(), str(source)))
    from demo_live import run_demo
    threading.Thread(target=run_demo,
                     args=(sys.modules[__name__], job_id, source, "LOCAL DEMO"),
                     daemon=True, name=f"demo-live-{job_id}").start()
    return {"ok": True, "job_id": job_id, "message": "Simulated live recording started. Watch Processing Activity and Clip Library."}


@app.post("/api/channels")
def add_channel(platform: str = Form(...), creator: str = Form(...),
                rights: bool = Form(False), ai_consent: bool = Form(False)):
    if not rights:
        raise HTTPException(400, "Confirm you have permission to record and reuse this creator's content")
    if ai_consent and not GEMINI_API_KEY:
        raise HTTPException(400, "Configure GEMINI_API_KEY before opting in to live AI analysis")
    try:
        handle = parse_creator(platform, creator)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if platform == "youtube" and not YT_KEY:
        raise HTTPException(400, "YouTube monitoring needs YOUTUBE_API_KEY in .env")
    if platform == "twitch" and not (TWITCH_ID and TWITCH_SECRET):
        raise HTTPException(400, "Twitch monitoring needs TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET")
    try:
        modify("INSERT INTO channels(id,platform,handle,rights,ai_consent) VALUES(?,?,?,1,?)",
               (uuid.uuid4().hex[:16], platform, handle, int(ai_consent)))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "This creator is already being monitored") from None
    return {"ok": True, "creator": handle}


@app.post("/api/channels/{channel_id}/check")
def check_now(channel_id: str):
    rows = select("SELECT * FROM channels WHERE id=?", (channel_id,))
    if not rows:
        raise HTTPException(404, "Creator not found")
    # Manual checks count toward API quota. Avoid rapid repeated requests.
    if rows[0]["last_checked"]:
        # minimum 60 sec between manually initiated checks
        next_check = float(rows[0]["next_check"] or 0)
        cadence = 20 * 60 if rows[0]["platform"] == "youtube" else 120
        if time.time() < next_check - cadence + 60:
            raise HTTPException(429, "Please allow at least 60 seconds between checks")
    def do_check():
        with check_lock:
            run_channel_check(rows[0])
    threading.Thread(target=do_check, daemon=True).start()
    return {"ok": True, "message": "Checking in the background"}


@app.post("/api/channels/{channel_id}/toggle")
def toggle_channel(channel_id: str):
    changed = modify("UPDATE channels SET active=1-active,next_check=0 WHERE id=?", (channel_id,))
    if not changed:
        raise HTTPException(404, "Creator not found")
    rows = select("SELECT active FROM channels WHERE id=?", (channel_id,))
    if rows and not rows[0]["active"]:
        stop_live_jobs_for_channel(channel_id)
    return {"ok": True, "active": bool(rows and rows[0]["active"])}


@app.delete("/api/channels/{channel_id}")
def delete_channel(channel_id: str):
    # Pause first, then stop any active recording; leave finished clips alone.
    modify("UPDATE channels SET active=0 WHERE id=?", (channel_id,))
    stop_live_jobs_for_channel(channel_id)
    changed = modify("DELETE FROM channels WHERE id=?", (channel_id,))
    if not changed:
        raise HTTPException(404, "Creator not found")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/stop")
def stop_job(job_id: str):
    jobs = select("SELECT id,channel_id,platform,status FROM jobs WHERE id=?", (job_id,))
    if not jobs:
        raise HTTPException(404, "Job not found")
    job = jobs[0]
    if job["status"] in ("done", "failed", "interrupted", "cancelled"):
        raise HTTPException(409, "This job is already finished")
    if job["channel_id"]:
        # Stop monitoring as well: the watcher must not start a new recording.
        modify("UPDATE channels SET active=0 WHERE id=?", (job["channel_id"],))
    request_job_stop(job_id)
    modify("UPDATE jobs SET status='stopping',error='Stop requested by user' WHERE id=? AND status NOT IN ('done','failed','cancelled')",
           (job_id,))
    return {"ok": True, "job_id": job_id, "status": "stopping",
            "message": "Stop requested. Recording is being terminated; active renders/API calls may take longer to finish."}


@app.post("/api/upload")
def upload_video(file: UploadFile = File(...), rights: bool = Form(False),
                 mode: str = Form("auto"), start: float = Form(0), end: float = Form(0),
                 layout: str = Form("blur"), focus: float = Form(50),
                 headline: str = Form(""), ai_consent: bool = Form(False)):
    if not rights:
        raise HTTPException(400, "Confirm this video is yours or licensed for editing")
    if mode not in ("auto", "manual", "montage", "ai"):
        raise HTTPException(400, "Select automatic or manual clipping mode")
    if mode == "ai":
        if not ai_consent:
            raise HTTPException(400, "AI mode requires consent to send video to Google Gemini")
        if not GEMINI_API_KEY:
            raise HTTPException(400, "Set GEMINI_API_KEY in your private Codespaces .env before using AI Story Editor")
    if layout not in ("blur", "focus", "auto"):
        raise HTTPException(400, "Choose a valid video layout")
    if not math.isfinite(focus) or not 0 <= focus <= 100:
        raise HTTPException(400, "Focus position must be between 0 and 100")
    headline = headline.strip()
    if len(headline) > 55 or any(ord(ch) < 32 for ch in headline):
        raise HTTPException(400, "Headline must be 55 characters or less, without control characters")
    if not headline:
        headline = "YOUR SELECTED MOMENT" if mode == "manual" else "LIVE HIGHLIGHT"
    if mode == "manual" and (not math.isfinite(start) or not math.isfinite(end)
                              or start < 0 or end - start < 3 or end - start > 90):
        raise HTTPException(400, "Manual clips must be between 3 and 90 seconds with a valid start time")
    name = (file.filename or "").lower()
    if Path(name).suffix not in (".mp4", ".mov", ".mkv", ".webm"):
        raise HTTPException(400, "Please upload MP4, MOV, MKV or WebM")
    job_id = uuid.uuid4().hex[:16]
    path = UPLOADS / f"{job_id}{Path(name).suffix}"
    total = 0
    try:
        with path.open("wb") as output:
            while chunk := file.file.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "Maximum upload is 2 GB")
                output.write(chunk)
        if total < 1000:
            raise HTTPException(400, "The uploaded file is empty or too small")
        if mode == "manual":
            try:
                duration = ffprobe_duration(path)
            except (ProcessingError, OSError) as exc:
                raise HTTPException(400, "Unable to read the uploaded video's duration") from exc
            if end > duration + 0.15:
                raise HTTPException(400, "End time exceeds the video duration")
        with connect() as db:
            db.execute("""INSERT INTO jobs(id,creator,platform,title,status,started,recording,stream_id,stream_url)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (job_id, Path(name).stem[:70], "upload", Path(name).name, "queued", utcnow(), str(path),
                 mode, json.dumps({"layout": layout, "focus": focus, "headline": headline}) if mode == "ai" else ""))
        if mode == "manual":
            processor = safe_process_manual_job
            args = (job_id, path, Path(name).stem[:30], start, end, layout, focus, headline)
        elif mode == "ai":
            processor = safe_process_ai_job
            args = (job_id, path, Path(name).stem[:30], layout, focus, headline)
        elif mode == "montage":
            processor = safe_process_montage_job
            args = (job_id, path, Path(name).stem[:30], layout, focus, headline)
        else:
            processor = safe_process_job
            args = (job_id, path, Path(name).stem[:30], layout, focus, headline)
        threading.Thread(target=processor, args=args, daemon=True).start()
        return {"ok": True, "job_id": job_id}
    except Exception:
        if not select("SELECT id FROM jobs WHERE id=?", (job_id,)):
            path.unlink(missing_ok=True)
        raise
    finally:
        file.file.close()


# Upload in small pieces: Codespaces' browser proxy can reject a 20+ MB POST.
# Keep the forwarded port PRIVATE; this development server has no user login.
@app.post("/api/upload/chunk")
def upload_chunk(session: str = Form(...), index: int = Form(...), total: int = Form(...),
                 chunk: UploadFile = File(...)):
    if not re.fullmatch(r"[0-9a-f]{32}", session) or total < 1 or total > 2048 or index < 0 or index >= total:
        raise HTTPException(400, "Invalid upload session or chunk number")
    body = chunk.file.read(CHUNK_SIZE_LIMIT + 1)
    if not body or len(body) > CHUNK_SIZE_LIMIT:
        raise HTTPException(413, "Each upload piece must be 1 MB or less")
    folder = UPLOAD_PARTS / session
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / f"{index:04d}.part"
    if destination.exists():
        if destination.stat().st_size != len(body):
            raise HTTPException(409, "Conflicting upload piece")
        return {"ok": True, "index": index}
    with destination.open("xb") as handle:
        handle.write(body)
    return {"ok": True, "index": index}


@app.post("/api/upload/complete")
def upload_complete(session: str = Form(...), total: int = Form(...),
                    filename: str = Form(...), rights: bool = Form(False),
                    mode: str = Form("auto"), start: float = Form(0), end: float = Form(0),
                    layout: str = Form("auto"), focus: float = Form(50),
                    headline: str = Form(""), ai_consent: bool = Form(False)):
    if not re.fullmatch(r"[0-9a-f]{32}", session) or total < 1 or total > 2048:
        raise HTTPException(400, "Invalid upload session")
    if not rights:
        raise HTTPException(400, "Confirm you own the footage or have editing rights")
    if Path(filename).name != filename or Path(filename.lower()).suffix not in (".mp4", ".mov", ".mkv", ".webm"):
        raise HTTPException(400, "Invalid video filename")
    folder = UPLOAD_PARTS / session
    if not folder.is_dir():
        raise HTTPException(400, "Upload session not found")
    joined = folder / ("joined" + Path(filename.lower()).suffix)
    try:
        parts = [folder / f"{i:04d}.part" for i in range(total)]
        if any(not p.is_file() for p in parts):
            raise HTTPException(400, "Some upload pieces are missing")
        count = 0
        with joined.open("wb") as output:
            for part in parts:
                count += part.stat().st_size
                if count > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "Maximum upload is 2 GB")
                with part.open("rb") as input_stream:
                    shutil.copyfileobj(input_stream, output)
        with joined.open("rb") as src:
            assembled = UploadFile(filename=filename, file=src)
            return upload_video(file=assembled, rights=rights, mode=mode, start=start,
                                end=end, layout=layout, focus=focus, headline=headline,
                                ai_consent=ai_consent)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@app.post("/api/jobs/{job_id}/retry-ai")
def retry_ai_job(job_id: str, consent: bool = Form(False)):
    """Retry an AI analysis using an already uploaded video, without reuploading."""
    if not consent:
        raise HTTPException(400, "Confirm you agree to send this video to Google Gemini again")
    if not GEMINI_API_KEY:
        raise HTTPException(400, "Configure GEMINI_API_KEY and restart the server first")
    jobs = select("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not jobs:
        raise HTTPException(404, "Processing job not found")
    job = jobs[0]
    ai_job = (job["stream_id"] == "ai" or
              (not job["stream_id"] and
               ("Gemini" in (job["error"] or "") or "AI Story" in (job["error"] or ""))))
    if job["platform"] != "upload" or not ai_job:
        raise HTTPException(400, "Only previous AI Story Editor uploads can be retried")
    if job["status"] not in ("failed", "interrupted"):
        raise HTTPException(409, "Only failed or interrupted AI jobs can be retried")
    video = Path(job["recording"] or "").resolve()
    if not video.is_relative_to(UPLOADS.resolve()) or not video.is_file():
        raise HTTPException(404, "Saved upload not found; please upload it again")
    options = {}
    if job["stream_id"] == "ai" and job["stream_url"]:
        try:
            options = json.loads(job["stream_url"])
        except (ValueError, TypeError):
            options = {}
    layout = options.get("layout", "auto")
    focus = options.get("focus", 50)
    headline = options.get("headline", "BEST GAMING MOMENTS")
    if layout not in ("auto", "focus", "blur"):
        layout = "auto"
    if not isinstance(focus, (int, float)) or not math.isfinite(focus) or not 0 <= focus <= 100:
        focus = 50
    if not isinstance(headline, str) or len(headline) > 55:
        headline = "BEST GAMING MOMENTS"
    # Compare-and-swap prevents two simultaneous retries from starting duplicate jobs.
    changed = modify(
        "UPDATE jobs SET status='queued',error='',ended=NULL,started=? WHERE id=? AND status IN ('failed','interrupted')",
        (utcnow(), job_id))
    if not changed:
        raise HTTPException(409, "Already retried")
    threading.Thread(target=safe_process_ai_job,
                     args=(job_id, video, job["creator"], layout, focus, headline),
                     daemon=True, name=f"retry-ai-{job_id}").start()
    return {"ok": True, "job_id": job_id, "message": "Retrying saved video with Gemini"}


@app.get("/api/clips/{clip_id}/cuts")
def download_cut_list(clip_id: str):
    rows = select("SELECT path FROM clips WHERE id=?", (clip_id,))
    if not rows:
        raise HTTPException(404, "Clip not found")
    path = Path(rows[0]["path"]).resolve()
    if not path.is_relative_to(CLIPS.resolve()):
        raise HTTPException(404, "Clip file missing")
    manifest = path.parent / "cut_list.json"
    if not manifest.is_file():
        raise HTTPException(404, "No cut list for this clip")
    return FileResponse(manifest, filename="momentraid-cut-list.json",
                        media_type="application/json")


@app.get("/api/clips/{clip_id}/video")
def clip_video(clip_id: str):
    rows = select("SELECT path FROM clips WHERE id=?", (clip_id,))
    if not rows:
        raise HTTPException(404, "Clip not found")
    path = Path(rows[0]["path"]).resolve()
    if not path.is_relative_to(CLIPS.resolve()) or not path.is_file():
        raise HTTPException(404, "Clip file is missing")
    return FileResponse(path, media_type="video/mp4", filename=path.name,
                        content_disposition_type="inline")


@app.get("/api/clips/{clip_id}/download")
def clip_download(clip_id: str):
    rows = select("SELECT path FROM clips WHERE id=?", (clip_id,))
    if not rows:
        raise HTTPException(404, "Clip not found")
    path = Path(rows[0]["path"]).resolve()
    if not path.is_relative_to(CLIPS.resolve()) or not path.is_file():
        raise HTTPException(404, "Clip file is missing")
    return FileResponse(path, filename=path.name, media_type="video/mp4")


if __name__ == "__main__":
    import uvicorn
    # Do not expose publicly without proper authentication and HTTPS proxy.
    uvicorn.run(app, host=os.getenv("MOMENTRAID_HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8000")))