"""MomentRaid Live — a self-hosted livestream watcher and Shorts generator.

Run locally with: python app.py
Requires FFmpeg. Automatic recording is ONLY for streams you have rights to capture.
The server is loopback-only by default and intentionally has no public auth.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, closing, suppress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import parse_qs, unquote, urlsplit

import requests
from dotenv import dotenv_values, load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

import captions
import logo
import youtube
from chat_highlights import CapturePosition, ChatClipEditor, ChatReactions
from media_signals import MediaSignals
from clip_editor import ClipEdit, render_clip_edit, transcribe_clip
from engine import (FACE_CAM_PRESETS, REEL_LAYOUTS, FacecamCrop, PanelOffsets, ProcessingError,
                    ffprobe_duration, make_highlights, render_short, validate_facecam_crop,
                    validate_gameplay_crop, validate_panel_offsets)
from facecam_preview import PreviewError, channel_facecam_preview
from montage import make_montage
from live_engine import (closed_segments, watch_closed_segments, render_live_segment,
                         DEFAULT_SEGMENT_SECONDS)
from provider_preview import ThumbnailError, fetch_live_thumbnail
from quality_editor import (DEFAULT_FALLBACK_MODEL, DEFAULT_MODEL, GeminiReviewModels,
                            LIVE_MAX_CLIP_SECONDS, LIVE_MIN_CLIP_SECONDS, check_quality_connection,
                            check_quality_video, make_quality_highlights)
from storage import StorageError, delete_clip as delete_saved_clip, delete_recording as delete_saved_recording, recording_size
from twitch_chat import TwitchChatAuth, TwitchChatError, read_twitch_chat

def twitch_credentials(env_file: Path | None) -> tuple[str, str]:
    if env_file is not None:
        settings = dotenv_values(env_file)
        client_id = (settings.get("TWITCH_CLIENT_ID") or "").strip()
        secret = (settings.get("TWITCH_CLIENT_SECRET") or "").strip()
        if client_id and secret:
            return client_id, secret
    return os.getenv("TWITCH_CLIENT_ID", "").strip(), os.getenv("TWITCH_CLIENT_SECRET", "").strip()


ROOT = Path(__file__).parent.resolve()
ENV_FILE = ROOT / ".env"
env_file_loaded = load_dotenv(ENV_FILE)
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
TWITCH_ID, TWITCH_SECRET = twitch_credentials(ENV_FILE if env_file_loaded else None)
twitch_chat_auth = TwitchChatAuth(TWITCH_ID, TWITCH_SECRET, DATA / "twitch_chat_auth.json")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
# Uploads start private so nothing goes public until you check it; use unlisted or public once you trust it.
YOUTUBE_PRIVACY = os.getenv("YOUTUBE_PRIVACY", "private").strip().lower()
if YOUTUBE_PRIVACY not in {"private", "unlisted", "public"}:
    YOUTUBE_PRIVACY = "private"
TELEGRAM_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
QUALITY_MODEL = os.getenv("QUALITY_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
QUALITY_FALLBACK_MODEL = os.getenv("QUALITY_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL).strip()
if QUALITY_FALLBACK_MODEL == QUALITY_MODEL:
    QUALITY_FALLBACK_MODEL = ""
QUALITY_MAX_WINDOWS = min(100, max(1, int(os.getenv("QUALITY_MAX_WINDOWS", "20"))))
CLIP_COUNT = min(max(int(os.getenv("CLIPS_PER_STREAM", "5")), 1), 12)
LIVE_SEGMENT_SECONDS = min(600, max(30, int(os.getenv("LIVE_SEGMENT_SECONDS", str(DEFAULT_SEGMENT_SECONDS)))))
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024 * 2  # 2 GiB
MIN_FREE_BYTES = max(0, int(os.getenv("MIN_FREE_DISK_MB", "256"))) * 1024 ** 2
DELETE_SOURCE_AFTER_EXPORT = os.getenv("DELETE_SOURCE_AFTER_EXPORT", "").lower() in {"1", "true", "yes"}
SAVE_CHAT_LOG = os.getenv("SAVE_CHAT_LOG", "").lower() in {"1", "true", "yes"}
# Strong clips get an AI caption automatically; weaker ones wait for the "Write with AI" button (saves Gemini quota).
AUTO_CAPTION_MIN_SCORE = float(os.getenv("AUTO_CAPTION_MIN_SCORE", "0.6") or 0.6)
UPLOAD_PARTS = DATA / "upload_parts"
UPLOAD_PARTS.mkdir(parents=True, exist_ok=True)
CHUNK_SIZE_LIMIT = 1024 * 1024  # Smaller pieces avoid Codespaces proxy 413
check_lock = threading.Lock()
checking_channels: set[str] = set()
check_workers: dict[str, threading.Thread] = {}
watcher_wakeup = threading.Event()
MAX_PARALLEL_CHECKS = 4
YOUTUBE_CHECK_SECONDS = 20 * 60
TWITCH_CHECK_SECONDS = 120
MANUAL_CHECK_SECONDS = 60
MAX_RECORDING_ATTEMPTS = 2
DEFAULT_FACECAM = "top-left"
LIVE_LAYOUTS = {"blur", "split", *REEL_LAYOUTS}
UPLOAD_LAYOUTS = LIVE_LAYOUTS | {"auto", "focus"}
stop_event = threading.Event()
twitch_token = {"value": "", "expires": 0}
creator_preview_cache: OrderedDict[tuple[str, str], tuple[float, bytes | None]] = OrderedDict()
creator_preview_lock = threading.Lock()
creator_preview_slots = threading.BoundedSemaphore(4)

# In-process cancellation registry. Only processes launched for a specific
# recorder job are terminated; never use broad process-name killing.
control_lock = threading.RLock()
cancel_events: dict[str, threading.Event] = {}
recorder_processes: dict[str, list[subprocess.Popen]] = {}
capture_threads: dict[str, threading.Thread] = {}
chat_sessions: dict[str, ChatReactions] = {}
clip_tasks_lock = threading.Lock()
clip_tasks: OrderedDict[str, dict] = OrderedDict()
upload_lock = threading.Lock()
pending_uploads: deque[tuple[Callable, tuple]] = deque()
upload_worker: threading.Thread | None = None


def require_disk_space(incoming: int = 0) -> None:
    if shutil.disk_usage(DATA).free < MIN_FREE_BYTES + incoming:
        raise ProcessingError("Disk space is low. Free space in Clip Library → Source videos.")


def require_upload_space(incoming: int) -> None:
    try:
        require_disk_space(incoming)
    except ProcessingError as exc:
        raise HTTPException(507, str(exc)) from exc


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
        must_stop = cancel_event_for(job_id).is_set() or stop_event.is_set()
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
    changed = modify("""UPDATE jobs SET status='cancelled',ended=?,error='Stopped by user',
              quality_status=CASE WHEN quality_status IN ('waiting','reviewing') THEN 'paused' ELSE quality_status END,
              quality_message=CASE WHEN quality_status IN ('waiting','reviewing') THEN 'This job was stopped.' ELSE quality_message END
              WHERE id=? AND status!='cancelled'""",
           (utcnow(), job_id))
    if changed:
        record_job_activity(job_id, "stopped", "Recording stopped by user.")


YOUTUBE_TOKEN = DATA / "youtube_token.txt"
youtube_login: dict = {}     # the sign-in in progress (device code); lost on restart, which is fine
youtube_uploads: dict = {}   # clip id -> "uploading" or the reason the last upload failed


def youtube_refresh_token() -> str:
    try:
        return YOUTUBE_TOKEN.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def youtube_ready() -> None:
    if not (YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET):
        raise HTTPException(400, "Set YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET in .env and restart MomentRaid.")


def write_caption(clip_id: str, force: bool = False) -> tuple[str, str]:
    """Have Gemini watch a clip and write its YouTube title/description. Returns (error, notes): error is ""
    on success; notes name any extras (profile, trending tags) that were unavailable. Never raises.
    force=True rewrites an existing caption (and clears its approval)."""
    if not GEMINI_API_KEY:
        return "Set GEMINI_API_KEY in .env and restart MomentRaid.", ""
    try:
        with captions.lock:
            row = select("""SELECT jobs.creator,jobs.platform,jobs.title AS stream_title,clips.reason
                            FROM clips JOIN jobs ON jobs.id=clips.job_id WHERE clips.id=?""", (clip_id,))
            if not row:
                return "Clip not found.", ""
            row, notes = row[0], []
            models = GeminiReviewModels(QUALITY_MODEL, QUALITY_FALLBACK_MODEL)
            transcript = None
            if app_setting("caption_mode") == "text":  # no video sent to Gemini; speech comes from the local transcriber
                try:
                    cues = transcribe_clip(library_clip_file(library_clip(clip_id)), DATA / "speech_models")
                    transcript = " ".join(cue.text for cue in cues)
                except ProcessingError:
                    transcript = ""
            profile = captions.get_profile(connect, row["platform"], row["creator"], GEMINI_API_KEY, QUALITY_MODEL, notes)
            title, description = captions.make_caption(
                library_clip_file(library_clip(clip_id)), profile, row["creator"], row["platform"], row["stream_title"],
                row["reason"], GEMINI_API_KEY, models, connect, notes, transcript)
        if force:
            modify("UPDATE clips SET yt_title=?, yt_description=?, approval='', rejected_at='' WHERE id=?", (title, description, clip_id))
        else:
            modify("UPDATE clips SET yt_title=?, yt_description=? WHERE id=? AND yt_title=''", (title, description, clip_id))
        return "", " ".join(notes)
    except captions.CaptionError as exc:
        return str(exc), ""
    except Exception as exc:  # A caption is a bonus; it must never break clip saving.
        print(f"Caption generation failed ({type(exc).__name__}).", file=sys.stderr)
        return "Could not write the caption.", ""


def app_setting(key: str, default: str = "") -> str:
    rows = select("SELECT value FROM app_settings WHERE key=?", (key,))
    return rows[0]["value"] if rows else default


def set_app_setting(key: str, value) -> None:
    modify("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (key, str(value)))


def youtube_privacy() -> str:
    value = app_setting("privacy", YOUTUBE_PRIVACY)
    return value if value in ("private", "unlisted", "public") else "private"  # a bad .env value must not break uploads


def auto_upload_settings() -> dict:
    return {"enabled": app_setting("auto_upload") == "1", "min_score": float(app_setting("auto_min_score", "0.6")),
            "per_day": int(app_setting("auto_per_day", "3")), "privacy": youtube_privacy()}


def auto_upload_today() -> int:
    return int(app_setting("auto_count", "0")) if app_setting("auto_day") == date.today().isoformat() else 0


def auto_upload(clip_id: str, score: float) -> None:
    """Upload a captioned clip (private, unlisted or public, as set on the dashboard) when auto-upload is on, the score is high enough and today's cap is not used up."""
    settings = auto_upload_settings()
    if not settings["enabled"] or score < settings["min_score"] or not youtube_refresh_token():
        return
    if not (YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET):
        return
    rows = select("SELECT yt_title,yt_description,yt_video_id FROM clips WHERE id=?", (clip_id,))
    if not rows or not rows[0]["yt_title"] or rows[0]["yt_video_id"]:
        return
    with control_lock:  # reserve a slot so clips finishing together cannot pass the cap
        used = auto_upload_today()
        if used >= settings["per_day"] or youtube_uploads.get(clip_id) == "uploading":
            return
        set_app_setting("auto_day", date.today().isoformat())  # shortcut: server-local day, not YouTube's Pacific quota day
        set_app_setting("auto_count", used + 1)
        youtube_uploads[clip_id] = "uploading"
    try:
        path = library_clip_file(library_clip(clip_id))
    except HTTPException:
        youtube_uploads.pop(clip_id, None)
        set_app_setting("auto_count", max(0, auto_upload_today() - 1))
        return
    modify("UPDATE clips SET approval='approved', rejected_at='' WHERE id=?", (clip_id,))
    upload_to_youtube(clip_id, path, rows[0]["yt_title"], rows[0]["yt_description"])
    if not select("SELECT yt_video_id FROM clips WHERE id=?", (clip_id,))[0]["yt_video_id"]:  # failed: give the slot back
        set_app_setting("auto_count", max(0, auto_upload_today() - 1))


def caption_slot() -> bool:
    """Reserve one automatic caption for today. False once the daily cap is used up, so a busy stream cannot burn the Gemini quota."""
    with control_lock:
        today = date.today().isoformat()
        used = int(app_setting("caption_count", "0")) if app_setting("caption_day") == today else 0
        if used >= int(app_setting("caption_per_day", "10")):
            return False
        set_app_setting("caption_day", today)
        set_app_setting("caption_count", used + 1)
        return True


def caption_then_upload(clip_id: str, score: float) -> None:
    if not write_caption(clip_id)[0]:
        auto_upload(clip_id, score)


def save_clip_if_running(job_id: str, item: dict) -> str | bool:
    if cancelled(job_id):
        return False
    clip_id = uuid.uuid4().hex[:16]
    # Use the same SQLite writer transaction as job stopping; no clip is
    # published after the stop status has been committed.
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        status = db.execute("SELECT status,channel_id,clips_published FROM jobs WHERE id=?", (job_id,)).fetchone()
        if cancelled(job_id) or not status or status[0] in ("stopping", "cancelled"):
            return False
        db.execute("""INSERT INTO clips(id,job_id,path,start,duration,score,created,title,reason,ordinal)
                      VALUES(?,?,?,?,?,?,?,?,?,?)""",
                   (clip_id, job_id, item["path"], item["start"], item["length"], item["score"],
                    utcnow(), item.get("title", ""), item.get("reason", ""), status["clips_published"] + 1))
        db.execute("UPDATE jobs SET clips_published=clips_published+1 WHERE id=?", (job_id,))
        if status["channel_id"]:
            try:
                db.execute("""INSERT INTO activity_events(channel_id,job_id,stage,message,created)
                              VALUES(?,?,?,?,?)""",
                           (status["channel_id"], job_id, "clip_saved",
                            f"Clip exported at stream offset {float(item['start']):.0f}s. Open Clip Library to play it.",
                            datetime.now(timezone.utc).isoformat(timespec="seconds")))
            except sqlite3.Error:
                pass  # The optional timeline must not prevent saving an export.
    if GEMINI_API_KEY and item.get("score", 0) >= AUTO_CAPTION_MIN_SCORE and caption_slot():
        threading.Thread(target=caption_then_upload, args=(clip_id, item.get("score", 0)), daemon=True, name="caption").start()
    return clip_id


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
    with closing(connect()) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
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
        for cache in ("profile_cache", "trend_cache"):  # creator research and trending tags, reused to save Gemini calls
            db.execute(f"CREATE TABLE IF NOT EXISTS {cache} (key TEXT PRIMARY KEY, value TEXT NOT NULL, fetched TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS clips_job ON clips(job_id)")
        db.execute("CREATE INDEX IF NOT EXISTS jobs_platform_stream ON jobs(platform,stream_id)")
        db.execute("""CREATE TABLE IF NOT EXISTS activity_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id TEXT NOT NULL, job_id TEXT DEFAULT '',
            stage TEXT NOT NULL, message TEXT NOT NULL, created TEXT NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS activity_channel_order ON activity_events(channel_id,id DESC)")
        settings_columns = (
            ("layout", "TEXT NOT NULL DEFAULT 'blur'"),
            ("facecam", "TEXT NOT NULL DEFAULT 'top-left'"),
            ("facecam_crop", "TEXT NOT NULL DEFAULT ''"),
            ("gameplay_crop", "TEXT NOT NULL DEFAULT ''"),
            ("panel_offsets", "TEXT NOT NULL DEFAULT ''"),
            ("quality_ai", "INTEGER NOT NULL DEFAULT 0"),
            ("chat_reactions", "INTEGER NOT NULL DEFAULT 0"),
        )
        for table, definitions in (
            ("channels", (*settings_columns, ("next_restart_check", "REAL NOT NULL DEFAULT 0"))),
            ("jobs", (*settings_columns, ("quality_windows", "INTEGER NOT NULL DEFAULT 0"),
                      ("quality_status", "TEXT NOT NULL DEFAULT ''"),
                      ("quality_message", "TEXT NOT NULL DEFAULT ''"),
                      ("clips_published", "INTEGER NOT NULL DEFAULT 0"),
                      ("source_recovered", "INTEGER NOT NULL DEFAULT 0"))),
            ("clips", (("title", "TEXT NOT NULL DEFAULT ''"), ("reason", "TEXT NOT NULL DEFAULT ''"),
                       ("saved", "INTEGER NOT NULL DEFAULT 0"), ("edited_path", "TEXT NOT NULL DEFAULT ''"),
                       ("edit_settings", "TEXT NOT NULL DEFAULT ''"), ("ordinal", "INTEGER NOT NULL DEFAULT 0"),
                       ("yt_video_id", "TEXT NOT NULL DEFAULT ''"), ("yt_title", "TEXT NOT NULL DEFAULT ''"), ("yt_description", "TEXT NOT NULL DEFAULT ''"),
                       ("approval", "TEXT NOT NULL DEFAULT ''"), ("rejected_at", "TEXT NOT NULL DEFAULT ''"))),
        ):
            existing = {column[1] for column in db.execute(f"PRAGMA table_info({table})")}
            for column, definition in definitions:
                if column not in existing:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            if table == "jobs" and "clips_published" not in existing:
                db.execute("""UPDATE jobs SET clips_published=(
                              SELECT COUNT(*) FROM clips WHERE clips.job_id=jobs.id)""")
            if table == "clips" and "ordinal" not in existing:
                db.execute("""WITH numbered AS (
                      SELECT id, ROW_NUMBER() OVER (PARTITION BY job_id ORDER BY rowid) AS position FROM clips
                    )
                    UPDATE clips SET ordinal=(SELECT position FROM numbered WHERE numbered.id=clips.id)""")
                db.execute("""UPDATE jobs SET clips_published=MAX(clips_published, (
                              SELECT COUNT(*) FROM clips WHERE clips.job_id=jobs.id))""")
        # Preserve a requested stop when the server exited before cleanup finished.
        db.execute("""UPDATE jobs SET
                      status=CASE WHEN status='stopping' THEN 'cancelled' ELSE 'interrupted' END,
                      error=CASE WHEN status='stopping' THEN 'Stopped by user'
                                 ELSE 'App stopped or restarted while this job was running' END,
                      quality_status=CASE WHEN quality_status IN ('waiting','reviewing') THEN 'paused' ELSE quality_status END,
                      quality_message=CASE WHEN quality_status IN ('waiting','reviewing')
                                           THEN 'MomentRaid restarted before this review finished.' ELSE quality_message END
                      WHERE status IN ('recording','processing','queued','analyzing','scanning','stopping')""")


def select(sql, params=()):
    with closing(connect()) as db, db:
        return [dict(row) for row in db.execute(sql, params).fetchall()]


def modify(sql, params=()):
    with closing(connect()) as db, db:
        return db.execute(sql, params).rowcount


def set_quality_status(job_id: str, status: str, message: str) -> None:
    changed = modify("""UPDATE jobs SET quality_status=?,quality_message=?
              WHERE id=? AND quality_ai=1 AND status IN ('recording','processing','analyzing')""",
           (status, message, job_id))
    if changed:
        event_stage = {"reviewing": "reviewing", "selected": "selected",
                       "no_highlight": "no_highlight", "paused": "review_paused",
                       "error": "review_error"}.get(status, status)
        record_job_activity(job_id, event_stage, message)


LIVE_REEL_NOT_FOUND = (
    f"No complete {LIVE_MIN_CLIP_SECONDS}–{LIVE_MAX_CLIP_SECONDS} second Reel found in the reviewed footage."
)


def set_quality_selection(job_id: str, count: int, *, live: bool = False) -> None:
    if count > 0:
        message = "1 highlight selected." if count == 1 else f"{count} highlights selected."
        set_quality_status(job_id, "selected", message)
    else:
        message = LIVE_REEL_NOT_FOUND if live else "No complete highlights found in the reviewed footage."
        set_quality_status(job_id, "no_highlight", message)


def validate_clip_settings(layout: str, facecam: str, quality_ai: bool, *, upload=False) -> None:
    if layout not in (UPLOAD_LAYOUTS if upload else LIVE_LAYOUTS):
        raise HTTPException(400, "Choose a valid video layout")
    if facecam not in FACE_CAM_PRESETS:
        raise HTTPException(400, "Choose a valid facecam position")
    if quality_ai and not GEMINI_API_KEY:
        raise HTTPException(400, "Set GEMINI_API_KEY in .env and restart to use Gemini highlight selection")


def parse_facecam_crop(raw: str, *, gameplay: bool = False) -> FacecamCrop | None:
    area = "Gameplay" if gameplay else "Facecam"
    if not isinstance(raw, str) or len(raw) > 256:
        raise HTTPException(400, f"{area} crop must be a box within the video")
    if not raw.strip():
        return None
    try:
        validate = validate_gameplay_crop if gameplay else validate_facecam_crop
        return validate(json.loads(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, f"{area} crop must be a box within the video") from exc


def parse_panel_offsets(raw: str) -> PanelOffsets | None:
    if not isinstance(raw, str) or len(raw) > 256:
        raise HTTPException(400, "Choose valid facecam and gameplay positions.")
    try:
        return validate_panel_offsets(json.loads(raw)) if raw.strip() else None
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, "Choose valid facecam and gameplay positions.") from exc


def encode_framing(value: FacecamCrop | PanelOffsets | None) -> str:
    return json.dumps(value, separators=(",", ":")) if value is not None else ""


async def facecam_settings_field(request: Request) -> str | None:
    # Form's normal string coercion treats a sent empty value as an omitted field.
    return (await request.form()).get("facecam_crop")


async def gameplay_settings_field(request: Request) -> str | None:
    return (await request.form()).get("gameplay_crop")


def require_reel_facecam(layout: str, crop: FacecamCrop | str | None) -> None:
    if layout in REEL_LAYOUTS and not crop:
        raise HTTPException(400, "Draw a facecam crop to use this Reel layout")


def upload_reel_options(layout: str, gameplay_crop: FacecamCrop | None, headline: str) -> dict:
    if layout not in REEL_LAYOUTS:
        return {}
    options = {"gameplay_crop": gameplay_crop} if gameplay_crop is not None else {}
    if headline and headline not in {"LIVE HIGHLIGHT", "YOUR SELECTED MOMENT", "BEST GAMING MOMENTS"}:
        options["hook"] = headline
    return options


def safe_activity_detail(message: str) -> str:
    """Keep private URLs and known API keys out of public activity messages."""
    result = str(message).replace("\r", " ").replace("\n", " ")
    result = re.sub(r"https?://[^\s]+", "[video URL]", result)
    for secret in (YT_KEY, TWITCH_ID, TWITCH_SECRET, GEMINI_API_KEY, TELEGRAM_TOKEN, YOUTUBE_CLIENT_SECRET):
        if secret:
            result = result.replace(secret, "[redacted]")
    return result[:350]


def record_activity(channel_id: str | None, job_id: str | None, stage: str, message: str,
                    *, once_per_job: bool = False) -> None:
    """Best-effort durable event logging must never stop recording."""
    if not channel_id:
        return
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with closing(connect()) as db, db:
            db.execute("""INSERT INTO activity_events(channel_id,job_id,stage,message,created)
                          SELECT ?,?,?,?,?
                          WHERE NOT ? OR NOT EXISTS (
                              SELECT 1 FROM activity_events WHERE channel_id=? AND job_id=? AND stage=?
                          )""",
                       (channel_id, job_id or "", stage, safe_activity_detail(message), stamp,
                        once_per_job, channel_id, job_id or "", stage))
            db.execute("""DELETE FROM activity_events WHERE id <=
                          (SELECT COALESCE(MAX(id),0) - 5000 FROM activity_events)""")
    except sqlite3.Error:
        pass  # An unavailable/locked activity table must not break capture.


def record_job_activity(job_id: str, stage: str, message: str) -> None:
    try:
        rows = select("SELECT channel_id FROM jobs WHERE id=?", (job_id,))
        if rows:
            record_activity(rows[0]["channel_id"], job_id, stage, message)
    except sqlite3.Error:
        pass



def notification(message: str):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      json={"chat_id": TELEGRAM_CHAT, "text": message[:3900]}, timeout=10)
    except requests.RequestException:
        pass


def notify_completed_job(job_id: str) -> None:
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT):
        return
    try:
        rows = select("""SELECT jobs.creator, COUNT(clips.id) AS total FROM jobs
                         LEFT JOIN clips ON clips.job_id=jobs.id
                         WHERE jobs.id=? AND jobs.status='done' GROUP BY jobs.id""", (job_id,))
    except sqlite3.Error:
        return
    if rows:
        job = rows[0]
        notification(f"✅ {job['creator']} finished. {job['total']} clips available in MomentRaid.")


def parse_creator(platform: str, raw: str):
    if platform not in ("youtube", "twitch"):
        raise ValueError("Choose YouTube or Twitch")
    raw = raw.strip()
    if not raw:
        raise ValueError("Paste a creator handle or channel URL")
    youtube_hosts = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
    twitch_hosts = {"twitch.tv", "www.twitch.tv", "m.twitch.tv"}
    path = raw.strip("/").split("/")
    domain = ""
    query = {}
    first_component = raw.split("/", 1)[0].lower()
    if "://" in raw or raw.startswith("//") or first_component in youtube_hosts | twitch_hosts:
        candidate = raw if "://" in raw else f"https://{raw.removeprefix('//')}"
        parts = urlsplit(candidate)
        domain = parts.hostname or ""
        known_hosts = youtube_hosts if platform == "youtube" else twitch_hosts
        if parts.scheme not in ("http", "https") or parts.username is not None or domain not in known_hosts:
            raise ValueError(f"Enter a {'YouTube' if platform == 'youtube' else 'Twitch'} URL")
        path = [unquote(segment) for segment in parts.path.strip("/").split("/")]
        query = parse_qs(parts.query)
    if platform == "youtube":
        video_id = ""
        if domain == "youtu.be" and len(path) == 1:
            video_id = path[0]
        elif domain and path == ["watch"]:
            video_id = query.get("v", [""])[0]
        elif domain and len(path) == 2 and path[0] in ("live", "shorts"):
            video_id = path[1]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return f"https://www.youtube.com/watch?v={video_id}"
        if domain != "youtu.be":
            handle = path[1] if len(path) >= 2 and path[0] == "channel" else path[0]
            if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", handle):
                return handle
            if handle.startswith("@"):
                name = unicodedata.normalize("NFC", handle[1:])
                if 1 <= len(name) <= 30 and any(char.isalnum() for char in name) and all(
                    char.isalnum() or char in "._-·" or unicodedata.category(char).startswith("M")
                    for char in name
                ):
                    return f"@{name}"
            if len(path) >= 2 and path[0] == "user" and re.fullmatch(r"[A-Za-z0-9._-]{1,100}", path[1]):
                return f"user/{path[1].lower()}"
        raise ValueError("Use a YouTube @handle, channel ID, channel URL, or video/live URL")

    handle = path[0].removeprefix("@").lower()
    reserved = {"directory", "downloads", "drops", "inventory", "search", "settings", "subscriptions",
                "turbo", "videos", "clips", "login", "signup"}
    channel_tab = len(path) == 2 and path[1] in {"about", "videos", "clips", "schedule", "collections"}
    if re.fullmatch(r"[a-z0-9_]{3,25}", handle) and handle not in reserved and (len(path) == 1 or channel_tab):
        return handle
    raise ValueError("Use a Twitch username or channel URL")


class PlatformAPIError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def platform_json(response: requests.Response, *, operation: str = "Platform API") -> dict:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code != 200:
        message = f"{operation} returned HTTP {response.status_code}."
        error = payload.get("error") if isinstance(payload, dict) else None
        entries = error.get("errors", []) if isinstance(error, dict) else []
        reasons = [item.get("reason") for item in entries if isinstance(item, dict)] if isinstance(entries, list) else []
        if any(reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded") for reason in reasons):
            message = "YouTube API quota was exceeded. Check quotas in Google Cloud Console."
        elif "accessNotConfigured" in reasons:
            message += " Enable YouTube Data API v3 in the Google Cloud project for your API key."
        elif operation == "Twitch authentication" and response.status_code in (400, 401, 403):
            message += " Verify that the Twitch Client ID and Secret are from the same app."
        elif operation == "Twitch live lookup" and response.status_code == 403:
            message += " Twitch refused the live status request. Check access from this server."
        elif operation == "YouTube Data API" and response.status_code == 403:
            message += " Verify that YouTube Data API v3 is enabled and the key restrictions allow this server."
        elif response.status_code in (401, 403):
            message += " Check the platform credentials and API access."
        raise PlatformAPIError(response.status_code, message)
    if not isinstance(payload, dict):
        raise RuntimeError("The platform API returned an invalid response.")
    return payload


def json_get(url, *, params, headers=None):
    operation = {
        "www.googleapis.com": "YouTube Data API",
        "api.twitch.tv": "Twitch live lookup",
    }.get(urlsplit(url).hostname, "Platform API")
    try:
        response = requests.get(url, params=params, headers=headers, timeout=20)
    except requests.RequestException:
        # Requests exceptions can include the full URL and embedded API key.
        raise RuntimeError(f"Could not reach {operation}. Check your network connection.") from None
    return platform_json(response, operation=operation)


def youtube_channel_for_video(url: str) -> str:
    video_id = parse_qs(urlsplit(url).query)["v"][0]
    response = json_get("https://www.googleapis.com/youtube/v3/videos", params={
        "part": "snippet", "id": video_id, "key": YT_KEY,
    })
    items = response.get("items", [])
    creator = items[0].get("snippet", {}).get("channelId", "") if items else ""
    if not isinstance(creator, str) or not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", creator):
        raise RuntimeError("Could not find a public YouTube creator for this video. Try the channel's @handle.")
    return creator


def youtube_creator_id(handle: str) -> str | None:
    if handle.startswith("UC"):
        return handle
    key = "forUsername" if handle.startswith("user/") else "forHandle"
    response = json_get("https://www.googleapis.com/youtube/v3/channels", params={
        "part": "id", key: handle.removeprefix("user/"), "key": YT_KEY,
    })
    items = response.get("items", [])
    return items[0]["id"] if items else None


def youtube_streams(channel_id: str) -> list[dict]:
    # search.list uses the separate Search Queries quota (default 100 calls/day).
    data = json_get("https://www.googleapis.com/youtube/v3/search", params={
        "part": "snippet", "channelId": channel_id, "eventType": "live",
        "type": "video", "maxResults": 5, "key": YT_KEY,
    })
    return data.get("items", [])


def youtube_live(channel: dict):
    if not YT_KEY:
        raise RuntimeError("Add YOUTUBE_API_KEY to .env first")
    cid = channel["channel_id"]
    if not cid:
        cid = youtube_creator_id(channel["handle"])
        if not cid:
            raise RuntimeError(f"Could not find YouTube creator {channel['handle']}")
        modify("UPDATE channels SET channel_id=? WHERE id=?", (cid, channel["id"]))
    for item in youtube_streams(cid):
        video_id = item.get("id", {}).get("videoId")
        if video_id:
            return {"id": video_id, "url": f"https://www.youtube.com/watch?v={video_id}",
                    "title": item.get("snippet", {}).get("title", "YouTube live")}
    return None


def twitch_access_token():
    if not (TWITCH_ID and TWITCH_SECRET):
        raise RuntimeError("Add TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET to .env first")
    if twitch_token["value"] and time.monotonic() < twitch_token["expires"]:
        return twitch_token["value"]
    try:
        response = requests.post("https://id.twitch.tv/oauth2/token", data={
            "client_id": TWITCH_ID, "client_secret": TWITCH_SECRET,
            "grant_type": "client_credentials",
        }, timeout=20)
    except requests.RequestException:
        raise RuntimeError("Could not contact Twitch to authenticate. Check your network connection.") from None
    result = platform_json(response, operation="Twitch authentication")
    token = result.get("access_token")
    remaining = result.get("expires_in")
    if not isinstance(token, str) or not token or not isinstance(remaining, int) or remaining <= 0:
        raise RuntimeError("Twitch returned an invalid access token.")
    twitch_token["value"] = token
    twitch_token["expires"] = time.monotonic() + remaining - min(300, remaining / 2)
    return twitch_token["value"]


def twitch_stream(handle: str) -> dict | None:
    def fetch_stream(token: str):
        return json_get("https://api.twitch.tv/helix/streams",
                        params={"user_login": handle},
                        headers={"Client-Id": TWITCH_ID, "Authorization": f"Bearer {token}"})

    token = twitch_access_token()
    try:
        data = fetch_stream(token)
    except PlatformAPIError as exc:
        if exc.status != 401:
            raise
        twitch_token["value"] = ""
        data = fetch_stream(twitch_access_token())
    streams = data.get("data", [])
    return streams[0] if streams else None


def twitch_live(channel: dict):
    stream = twitch_stream(channel["handle"])
    if stream is None:
        return None
    return {"id": str(stream["id"]), "url": f"https://www.twitch.tv/{channel['handle']}",
            "title": stream.get("title", "Twitch live")}


def youtube_preview_url(handle: str) -> str | None:
    if handle.startswith("https://"):
        video_id = parse_qs(urlsplit(handle).query)["v"][0]
        data = json_get("https://www.googleapis.com/youtube/v3/videos", params={
            "part": "snippet,liveStreamingDetails", "id": video_id, "key": YT_KEY,
        })
        streams = [
            entry for entry in data.get("items", [])
            if entry.get("snippet", {}).get("liveBroadcastContent") == "live"
            and not entry.get("liveStreamingDetails", {}).get("actualEndTime")
        ]
    else:
        cid = youtube_creator_id(handle)
        streams = youtube_streams(cid) if cid else []
    for stream in streams:
        thumbnails = stream.get("snippet", {}).get("thumbnails", {})
        for size in ("maxres", "standard", "high", "medium", "default"):
            url = thumbnails.get(size, {}).get("url")
            if isinstance(url, str) and url:
                return url
    return None


def get_creator_live_thumbnail(platform: str, handle: str, *, refresh: bool = False) -> bytes | None:
    if platform == "twitch" and not (TWITCH_ID and TWITCH_SECRET):
        raise ThumbnailError(400, "Set your Twitch Client ID and Secret in .env and restart MomentRaid.")
    if platform == "youtube" and not YT_KEY:
        raise ThumbnailError(400, "Set YOUTUBE_API_KEY in .env and restart MomentRaid.")

    key = (platform, handle.casefold())
    max_age = 3 if refresh else (45 if platform == "youtube" else 20)
    with creator_preview_lock:
        cached = creator_preview_cache.get(key)
        if cached and time.monotonic() - cached[0] < max_age:
            creator_preview_cache.move_to_end(key)
            return cached[1]
    if not creator_preview_slots.acquire(blocking=False):
        raise ThumbnailError(429, "Other previews are loading. Try again in a moment.")
    try:
        if platform == "twitch":
            stream = twitch_stream(handle)
            url = stream.get("thumbnail_url") if stream else None
        else:
            url = youtube_preview_url(handle)
        jpeg = fetch_live_thumbnail(platform, url) if url else None
    finally:
        creator_preview_slots.release()
    with creator_preview_lock:
        creator_preview_cache[key] = (time.monotonic(), jpeg)
        creator_preview_cache.move_to_end(key)
        if len(creator_preview_cache) > 24:
            creator_preview_cache.popitem(last=False)
    return jpeg


def check_channel(channel: dict):
    platform = channel["platform"]
    return youtube_live(channel) if platform == "youtube" else twitch_live(channel)


def safe_process_job(job_id: str, video: Path, creator: str,
                     layout: str = "blur", focus: float = 50, headline: str = "LIVE HIGHLIGHT",
                     facecam: str = DEFAULT_FACECAM, facecam_crop: FacecamCrop | None = None,
                     gameplay_crop: FacecamCrop | None = None):
    if cancelled(job_id):
        finish_stopped_job(job_id)
        return
    modify("UPDATE jobs SET status='processing', recording=? WHERE id=? AND status NOT IN ('stopping','cancelled')",
           (str(video), job_id))
    def on_clip(item):
        save_clip_if_running(job_id, item)
    try:
        check_not_cancelled(job_id)
        make_highlights(video, CLIPS / job_id, creator, count=CLIP_COUNT,
                        on_clip=on_clip, layout=layout,
                        focus=focus, headline=headline, facecam=facecam, facecam_crop=facecam_crop,
                        **upload_reel_options(layout, gameplay_crop, headline))
        check_not_cancelled(job_id)
        modify("UPDATE jobs SET status='done', ended=? WHERE id=? AND status!='stopping'",
               (utcnow(), job_id))
        record_job_activity(job_id, "finished", "Local fallback clipping finished.")
    except Exception as exc:
        if cancelled(job_id):
            finish_stopped_job(job_id)
        else:
            modify("UPDATE jobs SET status='failed', error=?, ended=? WHERE id=?",
                   (str(exc)[:1500], utcnow(), job_id))
            record_job_activity(job_id, "failed", f"Local fallback editor failed: {exc}")
    finally:
        if cancelled(job_id):
            finish_stopped_job(job_id)


def safe_process_montage_job(job_id: str, video: Path, creator: str,
                             layout: str = "auto", focus: float = 50,
                             headline: str = "BEST GAMING MOMENTS",
                             facecam: str = DEFAULT_FACECAM, quality_ai: bool = False,
                             facecam_crop: FacecamCrop | None = None,
                             gameplay_crop: FacecamCrop | None = None):
    if cancelled(job_id):
        finish_stopped_job(job_id)
        return
    modify("UPDATE jobs SET status=?,recording=? WHERE id=? AND status NOT IN ('stopping','cancelled')",
           ("analyzing" if quality_ai else "processing", str(video), job_id))
    def on_clip(item):
        save_clip_if_running(job_id, item)
    try:
        check_not_cancelled(job_id)
        reel_options = upload_reel_options(layout, gameplay_crop, headline)
        if quality_ai:
            set_quality_status(job_id, "reviewing", "Reviewing a video and audio preview.")
            clips = make_quality_highlights(
                video, CLIPS / job_id, creator, GEMINI_API_KEY,
                layout=layout, focus=focus, facecam=facecam, facecam_crop=facecam_crop, headline=headline,
                model=QUALITY_MODEL, check_active=lambda: check_not_cancelled(job_id), on_clip=on_clip,
                **reel_options,
            )
            set_quality_selection(job_id, len(clips))
        else:
            clips = make_montage(video, CLIPS / job_id, creator, layout=layout, focus=focus,
                                 headline=headline, facecam=facecam, facecam_crop=facecam_crop,
                                 on_clip=on_clip, **reel_options)
        check_not_cancelled(job_id)
        message = "" if clips else "No complete highlights were selected from the reviewed footage."
        modify("UPDATE jobs SET status='done', ended=?, error=? WHERE id=? AND status!='stopping'",
               (utcnow(), message, job_id))
    except Exception as exc:
        if cancelled(job_id):
            finish_stopped_job(job_id)
        else:
            message = str(exc)[:1500]
            if quality_ai:
                set_quality_status(job_id, "error", message)
            modify("UPDATE jobs SET status='failed', error=?, ended=? WHERE id=?",
                   (message, utcnow(), job_id))
    finally:
        if cancelled(job_id):
            finish_stopped_job(job_id)


def safe_process_manual_job(job_id: str, video: Path, creator: str, start: float, end: float,
                            layout: str = "blur", focus: float = 50,
                            headline: str = "YOUR SELECTED MOMENT", facecam: str = DEFAULT_FACECAM,
                            facecam_crop: FacecamCrop | None = None, gameplay_crop: FacecamCrop | None = None):
    if cancelled(job_id):
        finish_stopped_job(job_id)
        return
    modify("UPDATE jobs SET status='processing' WHERE id=? AND status NOT IN ('stopping','cancelled')",
           (job_id,))
    destination = CLIPS / job_id / "manual_short.mp4"
    try:
        check_not_cancelled(job_id)
        render_short(video, destination, start, end - start, creator, headline,
                     layout=layout, focus=focus, facecam=facecam, facecam_crop=facecam_crop,
                     **upload_reel_options(layout, gameplay_crop, headline))
        check_not_cancelled(job_id)
        save_clip_if_running(job_id, {"path": str(destination), "start": start,
                                     "length": end - start, "score": 0})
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


def process_queued_uploads() -> None:
    global upload_worker
    while True:
        with upload_lock:
            if not pending_uploads:
                upload_worker = None
                return
            processor, args = pending_uploads.popleft()
        job_id = args[0]
        try:
            check_not_cancelled(job_id)
            require_disk_space()
            processor(*args)
            prune_completed_source(job_id)
            notify_completed_job(job_id)
        except JobStopped:
            with suppress(sqlite3.Error):
                finish_stopped_job(job_id)
        except Exception as exc:
            with suppress(sqlite3.Error):
                modify("UPDATE jobs SET status='failed', error=?, ended=? WHERE id=? AND status='queued'",
                       (str(exc)[:1500], utcnow(), job_id))


def queue_upload(processor: Callable, args: tuple) -> None:
    global upload_worker
    with upload_lock:
        pending_uploads.append((processor, args))
        if upload_worker is not None:
            return
        upload_worker = threading.Thread(target=process_queued_uploads, daemon=True, name="upload-processor")
        try:
            upload_worker.start()
        except RuntimeError as exc:
            pending_uploads.pop()
            upload_worker = None
            modify("UPDATE jobs SET status='failed', error=?, ended=? WHERE id=?",
                   ("Could not start the upload editor.", utcnow(), args[0]))
            raise HTTPException(503, "Could not start the upload editor.") from exc


def merge_segments(parts: list[Path], target: Path):
    if not parts:
        raise ProcessingError("No playable recording segments to merge.")
    if len(parts) == 1:
        shutil.move(str(parts[0]), str(target))
        return
    require_disk_space(sum(part.stat().st_size for part in parts))
    listing = target.parent / "parts.txt"
    pending = target.with_name(f".{target.stem}.partial{target.suffix}")
    # segment paths are generated by us; quoting here is still explicit.
    listing.write_text("".join(f"file '{part.name}'\n" for part in parts), encoding="utf-8")
    try:
        result = subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "concat",
            "-i", str(listing), "-c", "copy", str(pending),
        ], capture_output=True, text=True, timeout=7200)
        if result.returncode or not pending.exists() or pending.stat().st_size < 1000:
            raise ProcessingError("Could not merge recorded parts. Individual segments are saved. "
                                  + result.stderr[-250:])
        ffprobe_duration(pending)
        pending.replace(target)
    finally:
        listing.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)
    for part in parts:
        part.unlink(missing_ok=True)


def recover_interrupted_recordings() -> None:
    jobs = select("""SELECT * FROM jobs WHERE status='interrupted' AND platform IN ('twitch','youtube')
                     AND source_recovered=0 ORDER BY rowid""")
    for job in jobs:
        job_id = job["id"]
        if stop_event.is_set():
            return
        folder = CHUNKS / job_id
        if job_id in {".", ".."} or folder.parent != CHUNKS or not folder.is_dir() or folder.is_symlink():
            continue
        with control_lock:
            if job_id in capture_threads:
                continue
            capture_threads[job_id] = threading.current_thread()
        try:
            target = folder / "full_stream.mkv"
            if target.is_symlink():
                raise ProcessingError("Recording path is outside its job's storage.")
            if not target.is_file():
                playable = []
                for part in closed_segments(folder, finished=True):
                    if stop_event.is_set():
                        return
                    if part.is_symlink():
                        break
                    try:
                        ffprobe_duration(part)
                    except (ProcessingError, subprocess.TimeoutExpired):
                        break
                    playable.append(part)
                if not playable:
                    continue
                merge_segments(playable, target)
            ffprobe_duration(target)
            modify("UPDATE jobs SET recording=? WHERE id=? AND status='interrupted'",
                   (str(target), job_id))
            if not (job["quality_ai"] or job["chat_reactions"] or job["clips_published"]):
                def publish(item):
                    if stop_event.is_set():
                        raise JobStopped()
                    save_clip_if_running(job_id, item)

                require_disk_space()
                offsets = parse_panel_offsets(job["panel_offsets"])
                make_highlights(target, CLIPS / job_id / "recovered", job["creator"],
                                count=CLIP_COUNT, on_clip=publish, layout=job["layout"],
                                facecam=job["facecam"], facecam_crop=parse_facecam_crop(job["facecam_crop"]),
                                gameplay_crop=parse_facecam_crop(job["gameplay_crop"], gameplay=True),
                                **({"panel_offsets": offsets} if offsets else {}))
            modify("UPDATE jobs SET source_recovered=1 WHERE id=?", (job_id,))
            record_job_activity(job_id, "source_recovered", "Recovered interrupted footage. Open Source videos to find it.")
        except Exception as exc:
            if not stop_event.is_set():
                record_job_activity(job_id, "warning", f"Source recovery is incomplete: {exc}")
        finally:
            with control_lock:
                capture_threads.pop(job_id, None)


def terminate_capture(process: subprocess.Popen) -> None:
    if process.poll() is None:
        try:
            process.terminate()
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        except ProcessLookupError:
            pass


def claim_quality_window(job_id: str) -> bool:
    return bool(modify("""UPDATE jobs SET quality_windows=quality_windows+1
        WHERE id=? AND status IN ('recording','processing')
          AND EXISTS (SELECT 1 FROM channels WHERE id=jobs.channel_id AND active=1 AND quality_ai=1)
          AND (SELECT COALESCE(SUM(other.quality_windows),0) FROM jobs AS other
               WHERE other.platform=jobs.platform AND other.stream_id=jobs.stream_id) < ?""",
                       (job_id, QUALITY_MAX_WINDOWS)))


def record_job(job_id: str, stream_url: str, creator: str):
    """Capture authorized live footage while analyzing finalized segments.

    The stream recorder and live highlight worker are independent: network
    delays and slow renders must never block stream capture.
    """
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        set_quality_status(job_id, "paused", "FFmpeg is required to record footage for review.")
        modify("UPDATE jobs SET status='failed', ended=?, error='FFmpeg/ffprobe not found' WHERE id=?",
               (utcnow(), job_id))
        record_job_activity(job_id, "failed", "FFmpeg/ffprobe not found; cannot start recording.")
        return
    settings = select("SELECT platform,quality_ai,chat_reactions FROM jobs WHERE id=?", (job_id,))
    if not settings:
        return
    quality_ai = bool(settings[0]["quality_ai"])
    chat_reactions = bool(settings[0]["chat_reactions"])
    twitch_capture = settings[0]["platform"] == "twitch"
    folder = CHUNKS / job_id
    log_path = folder / "recorder.log"
    live_log = folder / "live_processing.log"
    proc_stream = None
    proc_ffmpeg = None
    writer_done = threading.Event()
    job_stop = cancel_event_for(job_id)
    chat_stop = threading.Event()
    chat_thread = None
    chat_log = []
    capture_position = CapturePosition()
    reactions = ChatReactions(words=chat_words(), anything=app_setting("chat_mode") == "any")
    chat_editor = ChatClipEditor(reactions)
    signals = MediaSignals()
    live_clips = [0]
    log_lock = threading.Lock()
    quality_warning = ""
    quality_paused = False
    review_models = GeminiReviewModels(QUALITY_MODEL, QUALITY_FALLBACK_MODEL)

    def check_capture_active():
        check_not_cancelled(job_id)
        if stop_event.is_set():
            raise ProcessingError("App stopped while recording or processing")

    def log_issue(message, *, activity=True):
        if job_stop.is_set():
            return
        if activity:
            record_job_activity(job_id, "warning", message)
        with log_lock:
            line = f"{utcnow()} {str(message)[:650]}"
            try:
                with live_log.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError:
                print(line, file=sys.stderr)

    def add_live_clip(item):
        if stop_event.is_set() or not save_clip_if_running(job_id, item):
            return False
        live_clips[0] += 1
        return True

    def watch_chat():
        next_settings_check = 0.0
        enabled = False
        last_message = ""

        def should_listen():
            nonlocal enabled, next_settings_check
            if chat_stop.is_set() or job_stop.is_set() or stop_event.is_set():
                return False
            now = time.monotonic()
            if now >= next_settings_check:
                next_settings_check = now + 2
                selected = bool(select("""SELECT 1 FROM channels JOIN jobs ON channels.id=jobs.channel_id
                                          WHERE jobs.id=? AND channels.active=1 AND channels.rights=1
                                            AND channels.chat_reactions=1 AND channels.quality_ai=0""", (job_id,)))
                if enabled and not selected:
                    reactions.reset()
                enabled = selected
            return enabled

        def connected():
            nonlocal last_message
            last_message = ""
            reactions.set_connection("listening")
            record_job_activity(job_id, "chat_connected", "Watching Twitch chat for bursts of viewer reactions.")

        def message(user_id, content):
            reactions.observe(user_id, content, capture_position.seconds)
            # Kept so `python replay_chat.py` can re-test detector settings on a real stream.
            if not SAVE_CHAT_LOG:
                return
            try:
                if not chat_log:
                    chat_log.append((folder / "chat.jsonl").open("a", encoding="utf-8", buffering=1))
                chat_log[0].write(json.dumps({
                    "t": round(time.time(), 2), "u": hashlib.blake2s(user_id.encode(), digest_size=4).hexdigest(),
                    "m": content[:200], "p": capture_position.seconds}) + "\n")
            except (OSError, ValueError):
                pass

        while not (chat_stop.is_set() or job_stop.is_set() or stop_event.is_set()):
            delay = 2
            try:
                if should_listen():
                    if not last_message:
                        reactions.set_connection("connecting")
                    read_twitch_chat(twitch_chat_auth, creator, keep_running=should_listen,
                                     on_connected=connected, on_message=message)
            except (TwitchChatError, OSError, sqlite3.Error) as exc:
                delay = 8
                detail = str(exc) if isinstance(exc, TwitchChatError) else "Twitch chat could not continue. Recording is still running."
                if not chat_stop.is_set() and not job_stop.is_set():
                    reactions.set_connection("error", detail)
                    if detail != last_message:
                        record_job_activity(job_id, "chat_error", detail)
                        last_message = detail
            chat_stop.wait(delay)

    def current_editor_settings():
        # The next segment uses the current creator settings, without restarting capture.
        framing = select("""SELECT COALESCE(channels.layout,jobs.layout) AS layout,
                                   COALESCE(channels.facecam,jobs.facecam) AS facecam,
                                   COALESCE(channels.facecam_crop,jobs.facecam_crop) AS facecam_crop,
                                   COALESCE(channels.gameplay_crop,jobs.gameplay_crop) AS gameplay_crop,
                                   COALESCE(channels.panel_offsets,jobs.panel_offsets) AS panel_offsets,
                                   COALESCE(channels.quality_ai,jobs.quality_ai) AS quality_ai,
                                   COALESCE(channels.chat_reactions,jobs.chat_reactions) AS chat_reactions
                            FROM jobs LEFT JOIN channels ON channels.id=jobs.channel_id
                            WHERE jobs.id=?""", (job_id,))[0]
        framing["facecam_crop"] = parse_facecam_crop(framing["facecam_crop"])
        gameplay_crop = parse_facecam_crop(framing.pop("gameplay_crop"), gameplay=True)
        if gameplay_crop is not None:
            framing["gameplay_crop"] = gameplay_crop
        panel_offsets = parse_panel_offsets(framing.pop("panel_offsets"))
        if panel_offsets is not None and framing["layout"] in REEL_LAYOUTS:
            framing["panel_offsets"] = panel_offsets
        return framing

    def pick_quality(source, output_dir, name, **framing):
        def check_review_active():
            check_capture_active()
            if not select("""SELECT 1 FROM channels JOIN jobs ON jobs.channel_id=channels.id
                              WHERE jobs.id=? AND channels.active=1 AND channels.quality_ai=1""",
                          (job_id,)):
                raise ProcessingError("Gemini review is disabled for this creator. Recording continues.")

        def report_retry(message):
            record_job_activity(job_id, "review_retry", message)

        return make_quality_highlights(source, output_dir, name, GEMINI_API_KEY,
                                       count=2, model=review_models, live=True, check_active=check_review_active,
                                       on_retry=report_retry, **framing)

    def process_segment(source, index, offset):
        nonlocal quality_ai, chat_reactions, quality_warning, quality_paused
        check_capture_active()
        if twitch_capture:
            chat_editor.remember(source, offset)
        framing = current_editor_settings()
        use_quality = bool(framing.pop("quality_ai"))
        chat_requested = bool(framing.pop("chat_reactions"))
        use_chat = twitch_capture and chat_requested and not use_quality
        if use_quality != quality_ai:
            if not use_quality:
                editor = "Twitch chat reactions" if use_chat else "local editing"
                set_quality_status(job_id, "paused", f"Gemini is off. Upcoming segments use {editor}.")
                if quality_warning:
                    modify("UPDATE jobs SET error='' WHERE id=? AND error=?", (job_id, quality_warning))
            modify("UPDATE jobs SET quality_ai=? WHERE id=?", (int(use_quality), job_id))
            quality_ai = use_quality
            quality_warning = ""
            quality_paused = False
        if use_chat != chat_reactions:
            modify("UPDATE jobs SET chat_reactions=? WHERE id=?", (int(use_chat), job_id))
            chat_reactions = use_chat
        if chat_reactions:
            if reactions.snapshot()["state"] == "listening":
                record_job_activity(job_id, "chat_editing",
                                    f"Segment {index + 1} finished. Matching Twitch reactions to the recording.")
            previous_count = live_clips[0]
            for at, score, kind in signals.analyze(source, offset, sound=app_setting("signal_sound", "1") == "1",
                                                   motion=app_setting("signal_motion", "1") == "1"):
                reactions.add_signal(at, score, kind)
            chat_editor.render_ready(CLIPS / job_id / "chat", creator, finished=writer_done.is_set(),
                                     check_active=check_capture_active, on_clip=add_live_clip,
                                     on_error=log_issue, **framing)
            if live_clips[0] == previous_count:
                status = reactions.snapshot()
                if status["state"] == "listening":
                    if status["pending"]:
                        message = "A chat burst matched. Waiting for the recording around it to finish."
                    elif not status["messages"]:
                        message = "Connected to Twitch chat. Waiting for the first viewer message."
                    elif not status["video_clock"]:
                        message = "Chat is arriving. Waiting for the recorder’s video timestamp."
                    else:
                        message = (f"Received {status['messages']} chat messages. Most recent reaction window "
                                   f"had {status['viewers']} viewers. The burst threshold was {status['required_viewers']}.")
                    record_job_activity(job_id, "chat_waiting", message)
            return
        record_job_activity(job_id, "segment_ready",
                            f"Segment {index + 1} finished; starting {'Gemini review' if quality_ai else 'local editing'}.")
        if quality_ai:
            if quality_paused:
                record_job_activity(job_id, "review_paused",
                                    "Gemini paused: this segment will not produce a clip. Use offline mode in creator settings.")
                return
            if not GEMINI_API_KEY or not claim_quality_window(job_id):
                quality_paused = True
                quality_warning = ("Gemini review paused. Check the key, creator settings, or review limit. "
                                   "Recording continues.")
                log_issue(quality_warning)
                modify("UPDATE jobs SET error=? WHERE id=?", (quality_warning, job_id))
                set_quality_status(job_id, "paused", quality_warning)
                return
            set_quality_status(job_id, "reviewing", "Selecting short excerpts from this segment for Gemini review.")
        previous_count = live_clips[0]
        try:
            render_live_segment(source, index, offset, CLIPS / job_id, creator,
                                **framing,
                                quality_picker=pick_quality if quality_ai else None,
                                on_clip=add_live_clip)
            if quality_ai:
                if quality_warning:
                    modify("UPDATE jobs SET error='' WHERE id=? AND error=?", (job_id, quality_warning))
                    quality_warning = ""
                set_quality_selection(job_id, live_clips[0] - previous_count, live=True)
            elif live_clips[0] == previous_count:
                record_job_activity(job_id, "no_highlight",
                                    f"Local editor produced no clip from segment {index + 1}.")
        except (ProcessingError, OSError) as exc:
            if not quality_ai:
                raise
            if job_stop.is_set():
                return
            quality_warning = str(exc)[:500]
            log_issue(quality_warning, activity=False)
            modify("UPDATE jobs SET error=? WHERE id=?", (quality_warning, job_id))
            set_quality_status(job_id, "error", quality_warning)

    with control_lock:
        capture_threads[job_id] = threading.current_thread()
        if twitch_capture:
            chat_sessions[job_id] = reactions
    record_job_activity(job_id, "connecting",
                        "Starting Streamlink and FFmpeg; waiting for playable video.")
    try:
        check_capture_active()
        require_disk_space()
        folder.mkdir(parents=True, exist_ok=True)
        with log_path.open("wb") as log:
            proc_stream = subprocess.Popen([
                sys.executable, "-m", "streamlink", "--stdout", stream_url, RECORD_QUALITY[app_setting("record_quality", "best")],
            ], stdout=subprocess.PIPE, stderr=log)
            register_recorder_process(job_id, proc_stream)
            with proc_stream.stdout:
                check_capture_active()
                proc_ffmpeg = subprocess.Popen([
                    "ffmpeg", "-nostdin", "-hide_banner", "-v", "warning", "-i", "pipe:0",
                    "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", "segment",
                    "-segment_time", str(LIVE_SEGMENT_SECONDS), "-reset_timestamps", "1",
                    *(["-progress", "pipe:1"] if twitch_capture else []),
                    str(folder / "part_%04d.mkv"),
                ], stdin=proc_stream.stdout, stderr=log, stdout=subprocess.PIPE if twitch_capture else None)
            register_recorder_process(job_id, proc_ffmpeg)
            check_capture_active()
            if twitch_capture:
                threading.Thread(target=capture_position.read, args=(proc_ffmpeg.stdout,),
                                 daemon=True, name=f"capture-position-{job_id}").start()
                chat_thread = threading.Thread(target=watch_chat, daemon=True, name=f"twitch-chat-{job_id}")
                chat_thread.start()
            worker = threading.Thread(target=watch_closed_segments,
                                      args=(folder, writer_done, process_segment),
                                      kwargs={"stop": job_stop, "shutdown": stop_event,
                                              "on_error": log_issue},
                                      daemon=True, name=f"live-highlights-{job_id}")
            worker.start()
            video_detected = False
            next_disk_check = time.monotonic()
            low_disk_warning = ""
            while proc_ffmpeg.poll() is None:
                check_capture_active()
                now = time.monotonic()
                if not low_disk_warning and now >= next_disk_check:
                    next_disk_check = now + 5
                    try:
                        require_disk_space()
                    except ProcessingError as exc:
                        low_disk_warning = str(exc)
                        log_issue(low_disk_warning)
                        terminate_capture(proc_stream)
                if not video_detected:
                    first = folder / "part_0000.mkv"
                    try:
                        video_detected = first.stat().st_size > 1024
                    except OSError:
                        video_detected = False
                    if video_detected:
                        record_job_activity(job_id, "recording",
                                            f"Receiving video. Waiting for first completed ~{LIVE_SEGMENT_SECONDS}s segment.")
                try:
                    proc_ffmpeg.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    continue
            check_capture_active()
            try:
                stream_status = proc_stream.wait(timeout=3)
            except subprocess.TimeoutExpired:
                terminate_capture(proc_stream)
                stream_status = proc_stream.returncode
        # The last segment becomes safe to read only after the recorder ends.
        modify("UPDATE jobs SET status='processing' WHERE id=? AND status='recording'", (job_id,))
        record_job_activity(job_id, "finishing",
                            "Stream ended. Finishing the last segment and saving the source recording.")
        chat_stop.set()
        if chat_thread is not None:
            chat_thread.join(timeout=1.5)
        writer_done.set()
        while worker.is_alive():
            worker.join(timeout=1)
            check_capture_active()
        check_capture_active()
        parts = closed_segments(folder, finished=True)
        if not parts:
            with log_path.open("rb") as log:
                log.seek(max(0, log_path.stat().st_size - 6_000))
                tail = log.read().decode(errors="replace")
            message = "No playable recording produced. Platform access may be restricted."
            if "[plugins.youtube]" in tail.casefold() and "login_required" in tail.casefold():
                message = "YouTube required sign-in or verification. No footage was recorded."
            raise ProcessingError(f"{message} {tail[-750:].strip()}".strip())
        issue = low_disk_warning
        if not issue and (proc_ffmpeg.returncode or stream_status):
            issue = "Capture ended with an error. Available footage was saved. See recorder.log for details."
        target = folder / "full_stream.mkv"
        merge_segments(parts, target)
        check_capture_active()
        if live_clips[0] or quality_ai or chat_reactions:
            if quality_ai:
                issue = " ".join(filter(None, (issue, quality_warning)))
                if not live_clips[0] and not issue:
                    issue = LIVE_REEL_NOT_FOUND
            elif chat_reactions and not live_clips[0] and not issue:
                issue = "No qualifying Twitch chat reactions produced a clip."
            modify("UPDATE jobs SET status='done',ended=?,recording=?,error=? WHERE id=? AND status='processing'",
                   (utcnow(), str(target), issue, job_id))
            record_job_activity(job_id, "finished",
                                f"Stream finished; {live_clips[0]} clips exported." + (" " + issue if issue else ""))
        else:
            # Maintain the original audio-based fallback if no live highlight was found.
            if issue:
                modify("UPDATE jobs SET error=? WHERE id=?", (issue, job_id))
            record_job_activity(job_id, "fallback",
                                "No live clips produced. Trying local clipping on the complete saved recording.")
            framing = current_editor_settings()
            framing.pop("quality_ai")
            framing.pop("chat_reactions")
            safe_process_job(job_id, target, creator, **framing)
        notify_completed_job(job_id)
    except Exception as exc:
        if cancelled(job_id):
            pass  # Finish the stop after the recorder processes have exited.
        elif stop_event.is_set():
            if quality_ai:
                set_quality_status(job_id, "paused", "MomentRaid stopped before the next review finished.")
            modify("UPDATE jobs SET status='interrupted', ended=?, error=? WHERE id=?",
                   (utcnow(), "App stopped while recording or processing", job_id))
            record_job_activity(job_id, "interrupted", "MomentRaid stopped before capture finished.")
        else:
            log_issue(str(exc))
            modify("""UPDATE jobs SET status='failed',ended=?,error=?,
                      quality_status=CASE WHEN quality_status IN ('waiting','reviewing') THEN 'paused' ELSE quality_status END,
                      quality_message=CASE WHEN quality_status IN ('waiting','reviewing')
                                           THEN 'Capture stopped before the review finished.' ELSE quality_message END
                      WHERE id=?""",
                   (utcnow(), str(exc)[:1500], job_id))
            record_job_activity(job_id, "failed",
                                "Capture/processing failed; see job details or the recorder log.")
    finally:
        chat_stop.set()
        for handle in chat_log:
            handle.close()
        for proc in (proc_ffmpeg, proc_stream):
            if proc is not None:
                terminate_capture(proc)
        writer_done.set()
        with control_lock:
            recorder_processes.pop(job_id, None)
            capture_threads.pop(job_id, None)
            chat_sessions.pop(job_id, None)
        if cancelled(job_id):
            finish_stopped_job(job_id)
        prune_completed_source(job_id)


def claim_channel_check(channel_id: str, *, manual: bool, restart: bool = False) -> dict | None:
    """Reserve a fresh check before contacting the provider or starting a worker."""
    with check_lock, closing(connect()) as db, db:
        if not manual and len(checking_channels) >= MAX_PARALLEL_CHECKS:
            return None
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
        if row is None:
            if manual:
                raise HTTPException(404, "Creator not found")
            return None
        if not row["active"] or not row["rights"]:
            if manual:
                raise HTTPException(409, "Resume monitoring this creator before checking")
            return None
        if channel_id in checking_channels:
            if manual:
                raise HTTPException(429, "A live status check is already running")
            return None
        cadence = YOUTUBE_CHECK_SECONDS if row["platform"] == "youtube" else TWITCH_CHECK_SECONDS
        now = time.time()
        if restart:
            if not can_restart_capture(current_capture_attempts(db, row)):
                raise HTTPException(409, "A stopped, interrupted, or failed capture must still be live to restart.")
            earliest = row["next_restart_check"]
        elif manual:
            earliest = row["next_check"] - cadence + MANUAL_CHECK_SECONDS
        else:
            earliest = row["next_check"]
        if now < earliest:
            if manual:
                retry_after = max(1, math.ceil(earliest - now))
                action = "restarting capture again" if restart else "another check"
                raise HTTPException(429, f"Try {action} in {retry_after} seconds",
                                    headers={"Retry-After": str(retry_after)})
            return None
        next_check = now + cadence
        next_restart = now + MANUAL_CHECK_SECONDS if restart else row["next_restart_check"]
        db.execute("UPDATE channels SET next_check=?,last_checked=?,next_restart_check=? WHERE id=?",
                   (next_check, utcnow(), next_restart, channel_id))
        db.commit()
        checking_channels.add(channel_id)
        return {**dict(row), "next_check": next_check, "manual_check": manual}


def capture_attempts(db: sqlite3.Connection, platform: str, stream_id: str) -> list[sqlite3.Row]:
    return db.execute("""SELECT id,status,clips_published FROM jobs WHERE platform=? AND stream_id=?
                         ORDER BY CASE WHEN status IN ('done','failed','interrupted','cancelled')
                                       THEN 1 ELSE 0 END, rowid DESC LIMIT ?""",
                      (platform, stream_id, MAX_RECORDING_ATTEMPTS)).fetchall()


def current_capture_attempts(db: sqlite3.Connection, channel: dict | sqlite3.Row) -> list[sqlite3.Row]:
    if channel["status"] != "live" or not channel["last_live_id"]:
        return []
    return capture_attempts(db, channel["platform"], channel["last_live_id"])


def capture_block_reason(attempts: list[sqlite3.Row], *, restart: bool = False) -> str:
    if not attempts:
        return ""
    latest = attempts[0]
    status = latest["status"]
    if (status not in ("done", "failed", "interrupted", "cancelled")
            or any(capture_active(job["id"]) for job in attempts)):
        return "capture_active"
    if status == "done":
        return "already_finished"
    if restart:
        return ""
    if status == "cancelled":
        return "stopped"
    if len(attempts) >= MAX_RECORDING_ATTEMPTS:
        return "retry_limit"
    return status if latest["clips_published"] else ""


def can_restart_capture(attempts: list[sqlite3.Row]) -> bool:
    return bool(attempts and not capture_block_reason(attempts, restart=True))


CAPTURE_STATUS_MESSAGES = {
    "capture_active": ("capture_active", "A capture for this broadcast is in progress or finishing."),
    "already_finished": ("already_finished", "Capture already finished for this broadcast."),
    "stopped": ("capture_stopped", "Capture was stopped. Use Restart capture while the broadcast is live."),
    "interrupted": ("capture_interrupted", "Capture was interrupted. Use Restart capture to record again."),
    "failed": ("capture_failed", "Capture failed. Use Restart capture to record again."),
    "retry_limit": ("retry_limit", "Automatic attempts ended. Use Restart capture to try again."),
}


def record_detected_stream(channel: dict, live: dict, *, restart: bool = False) -> str | None:
    channel_id = channel["id"]
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("""UPDATE channels SET status='live',error='',last_live_id=?
                                WHERE id=? AND next_check=? AND active=1 AND rights=1""",
                             (live["id"], channel_id, channel["next_check"])).rowcount
        if not changed:
            return None
        previous = capture_attempts(db, channel["platform"], live["id"])
        if capture_block_reason(previous, restart=restart):
            return None
        job_id = uuid.uuid4().hex[:16]
        options = db.execute("""SELECT layout,facecam,quality_ai,facecam_crop,gameplay_crop,chat_reactions,panel_offsets
                                FROM channels WHERE id=?""",
                             (channel_id,)).fetchone()
        db.execute("""INSERT INTO jobs(id,channel_id,creator,platform,stream_id,stream_url,title,status,started,
                                       layout,facecam,quality_ai,facecam_crop,gameplay_crop,chat_reactions,panel_offsets,
                                       quality_status,quality_message)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (job_id, channel_id, channel["handle"], channel["platform"],
                    live["id"], live["url"], live["title"], "recording", utcnow(), *options,
                    "waiting" if options["quality_ai"] else "",
                    "Waiting for the first recorded segment." if options["quality_ai"] else ""))
        return job_id


def perform_channel_check(channel: dict, *, restart: bool = False) -> None:
    channel_id = channel["id"]
    reservation = (channel_id, channel["next_check"])
    show_check = channel.get("manual_check") or not channel.get("last_checked")
    try:
        if stop_event.is_set():
            return
        if show_check:
            record_activity(channel_id, None, "checking", f"Checking {channel['platform'].title()} for a live broadcast.")
        live = check_channel(channel)
        if stop_event.is_set():
            return
        if live is None:
            changed = modify("""UPDATE channels SET status='offline',error=''
                      WHERE id=? AND next_check=? AND active=1""", reservation)
            if changed and (show_check or channel["status"] != "offline"):
                record_activity(channel_id, None, "offline", "No live broadcast found at this check.")
            return
        restart = restart and live["id"] == channel["last_live_id"]
        job_id = record_detected_stream(channel, live, restart=restart)
        if job_id is None:
            with closing(connect()) as db, db:
                current = db.execute("""SELECT 1 FROM channels WHERE id=? AND next_check=? AND active=1
                                        AND rights=1 AND last_live_id=?""", (*reservation, live["id"])).fetchone()
                attempts = capture_attempts(db, channel["platform"], live["id"]) if current else []
            reason = capture_block_reason(attempts, restart=restart)
            if reason:
                stage, message = CAPTURE_STATUS_MESSAGES[reason]
                record_activity(channel_id, attempts[0]["id"], stage, message, once_per_job=not show_check)
            return
        record_job_activity(job_id, "detected", "Restart requested; new capture job created." if restart
                            else "Live broadcast detected; capture job created.")
        try:
            threading.Thread(
                target=record_job,
                args=(job_id, live["url"], channel["handle"]),
                daemon=True, name=f"record-{job_id}",
            ).start()
        except RuntimeError:
            set_quality_status(job_id, "paused", "Capture could not start.")
            modify("UPDATE jobs SET status='failed',ended=?,error=? WHERE id=?",
                   (utcnow(), "Could not start the recording worker", job_id))
            record_job_activity(job_id, "failed", "Recording worker could not start.")
            raise
    except Exception as exc:
        modify("""UPDATE channels SET status='error',error=?
                  WHERE id=? AND next_check=? AND active=1""",
               (str(exc)[:500], *reservation))
        record_activity(channel_id, None, "check_error", str(exc))
    finally:
        with check_lock:
            checking_channels.discard(channel_id)
            check_workers.pop(channel_id, None)
        watcher_wakeup.set()


def run_channel_check(channel_id: str, *, manual: bool = False,
                      restart: bool = False, background: bool = False) -> None:
    channel = claim_channel_check(channel_id, manual=manual, restart=restart)
    if channel is None:
        return
    if not background:
        perform_channel_check(channel, restart=restart)
        return

    try:
        with check_lock:
            if stop_event.is_set():
                checking_channels.discard(channel_id)
                return
            worker = threading.Thread(target=perform_channel_check, args=(channel,),
                                      kwargs={"restart": restart}, daemon=True, name=f"check-{channel_id}")
            check_workers[channel_id] = worker
            worker.start()
    except RuntimeError as exc:
        with check_lock:
            checking_channels.discard(channel_id)
            check_workers.pop(channel_id, None)
        message = "Could not start a live status check. Try again later."
        if manual:
            raise HTTPException(503, message) from exc
        record_activity(channel_id, None, "check_error", message)


def purge_rejected() -> None:
    """Delete clips rejected more than the chosen number of days ago. Never touches Saved clips. 0 = off."""
    days = int(app_setting("reject_days", "0"))
    if days < 1:
        return
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    for row in select("SELECT id FROM clips WHERE approval='rejected' AND saved=0 AND rejected_at!='' AND rejected_at<?", (cutoff,)):
        try:
            delete_saved_clip(connect, CLIPS, row["id"])
        except StorageError as exc:
            print(f"Could not delete a rejected clip ({exc}).", file=sys.stderr)


def watcher():
    last_purge = 0.0
    while not stop_event.is_set():
        if time.monotonic() - last_purge > 3600:
            last_purge = time.monotonic()
            try:
                purge_rejected()
            except sqlite3.Error as exc:
                print(f"Rejected-clip cleanup will retry ({type(exc).__name__}).", file=sys.stderr)
        # Clear before reading the watchlist so additions during a scan wake the next pass.
        watcher_wakeup.clear()
        try:
            due = select("SELECT id FROM channels WHERE active=1 AND rights=1 AND next_check<=? ORDER BY next_check",
                         (time.time(),))
            for channel in due:
                if stop_event.is_set():
                    break
                with check_lock:
                    if len(checking_channels) >= MAX_PARALLEL_CHECKS:
                        break
                run_channel_check(channel["id"], background=True)
        except sqlite3.Error as exc:
            print(f"Live status checks will retry ({type(exc).__name__}).", file=sys.stderr)
        if not stop_event.is_set():
            watcher_wakeup.wait(15)


@asynccontextmanager
async def lifespan(_app):
    setup_db()
    stop_event.clear()
    worker = threading.Thread(target=watcher, daemon=True, name="channel-watcher")
    recovery = threading.Thread(target=recover_interrupted_recordings, daemon=True, name="source-recovery")
    recovery.start()
    worker.start()
    try:
        yield
    finally:
        stop_event.set()
        watcher_wakeup.set()
        with check_lock:
            checks = list(check_workers.values())
        with control_lock:
            recorders = list(capture_threads.values())
            processes = [process for group in recorder_processes.values() for process in group]
        for process in processes:
            if process.poll() is None:
                with suppress(OSError):
                    process.terminate()
        with upload_lock:
            pending_uploads.clear()
            uploads = [upload_worker] if upload_worker else []
        deadline = time.monotonic() + 8
        for thread in dict.fromkeys([*recorders, worker, *checks, recovery, *uploads]):
            thread.join(timeout=max(0, deadline - time.monotonic()))
        for process in processes:
            if process.poll() is None:
                with suppress(OSError):
                    process.kill()


app = FastAPI(title="MomentRaid Live", docs_url="/api/docs", lifespan=lifespan)
DASHBOARD_CSRF_TOKEN = secrets.token_urlsafe(32)


def http_origin(value: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(value)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                or parts.path not in {"", "/"} or parts.query or parts.fragment):
            return None
        port = parts.port
        return parts.scheme, parts.hostname, port if port is not None else (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None


def public_origins() -> set[tuple[str, str, int]]:
    candidates = [os.getenv("MOMENTRAID_PUBLIC_ORIGIN", "").strip()]
    name = os.getenv("CODESPACE_NAME")
    domain = os.getenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN")
    if name and domain:
        candidates.append(f"https://{name}-{os.getenv('PORT', '8000')}.{domain}")
    return {origin for candidate in candidates if (origin := http_origin(candidate)) is not None}


@app.middleware("http")
async def protect_browser_writes(request: Request, call_next):
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return await call_next(request)
    origins = request.headers.getlist("origin")
    site = request.headers.get("sec-fetch-site")
    if not origins and site not in {"same-site", "cross-site"}:
        return await call_next(request)

    target = http_origin(f"{request.scope.get('scheme', 'http')}://{request.headers.get('host', '')}")
    origin = http_origin(origins[0]) if len(origins) == 1 else None
    matching_origin = origin is not None and (origin == target or origin in public_origins())

    # Codespaces and other proxies can rewrite the scheme or host seen by the app.
    # The dashboard sends the token from its HTML with each write.
    token = request.headers.get("x-momentraid-csrf", "")
    from_dashboard = (len(origins) == 1 and site in {None, "same-origin"} and token.isascii()
                      and secrets.compare_digest(token, DASHBOARD_CSRF_TOKEN))
    if site == "cross-site" or not (matching_origin or from_dashboard):
        return JSONResponse({"detail": "Refresh the MomentRaid dashboard in its own tab, then try again."},
                            status_code=403)
    return await call_next(request)


@app.get("/", response_class=HTMLResponse)
def index():
    html = INDEX.read_text(encoding="utf-8").replace("__MOMENTRAID_CSRF__", DASHBOARD_CSRF_TOKEN, 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/api/overview")
def overview():
    jobs = select("""SELECT id,channel_id,creator,platform,stream_id,stream_url,title,status,
                            started,ended,recording,layout,facecam,quality_ai,facecam_crop,gameplay_crop,panel_offsets,
                            quality_status,quality_message,
                            CASE WHEN platform='upload' AND quality_ai=0
                                 AND status IN ('failed','interrupted')
                                 AND (stream_id='ai' OR error LIKE '%Gemini%' OR error LIKE '%AI Story%')
                                 THEN 'Previously saved upload. Upload the source again to process it locally.'
                                 ELSE error END AS error
                     FROM jobs ORDER BY rowid DESC LIMIT 25""")
    recordings = select("""SELECT id,platform,creator,title,status,recording,started,ended
                            FROM jobs WHERE status IN ('done','failed','interrupted','cancelled')
                              AND platform!='demo' ORDER BY rowid DESC""")
    for recording in recordings:
        recording["recording_bytes"] = recording_size(recording, UPLOADS, CHUNKS)
        recording["has_recording"] = recording["recording_bytes"] > 0
    recordings = [recording for recording in recordings if recording["has_recording"]]
    recordings_by_job = {recording["id"]: recording["recording_bytes"] for recording in recordings}
    with control_lock:
        active_chat = chat_sessions.copy()
    for job in jobs:
        job["facecam_crop"] = parse_facecam_crop(job["facecam_crop"])
        job["gameplay_crop"] = parse_facecam_crop(job["gameplay_crop"], gameplay=True)
        job["panel_offsets"] = parse_panel_offsets(job["panel_offsets"])
        job["recording_bytes"] = recordings_by_job.get(job["id"], 0)
        job["has_recording"] = job["recording_bytes"] > 0
        if job["id"] in active_chat and job["status"] in ("recording", "processing"):
            job["chat"] = active_chat[job["id"]].snapshot()
        if job["platform"] in ("twitch", "youtube") and job["status"] == "recording":
            first_segment = CHUNKS / job["id"] / "part_0000.mkv"
            try:
                job["capture_started"] = first_segment.stat().st_size > 1024
            except OSError:
                job["capture_started"] = False
    channels = select("""SELECT id,platform,handle,channel_id,active,rights,last_checked,
                                status,error,last_live_id,next_check,layout,facecam,quality_ai,
                                facecam_crop,gameplay_crop,chat_reactions,panel_offsets
                         FROM channels ORDER BY rowid DESC""")
    with check_lock:
        in_progress = checking_channels.copy()
    for channel in channels:
        channel["checking"] = channel["id"] in in_progress
        channel["facecam_crop"] = parse_facecam_crop(channel["facecam_crop"])
        channel["gameplay_crop"] = parse_facecam_crop(channel["gameplay_crop"], gameplay=True)
        channel["panel_offsets"] = parse_panel_offsets(channel["panel_offsets"])
    with closing(connect()) as db, db:
        for channel in channels:
            attempts = current_capture_attempts(db, channel)
            latest = attempts[0] if attempts else None
            reason = capture_block_reason(attempts)
            if latest and not reason:
                reason = latest["status"]
            channel["capture_job_id"] = latest["id"] if latest else None
            channel["capture_block_reason"] = reason
            channel["can_restart_capture"] = bool(
                channel["active"] and channel["rights"] and can_restart_capture(attempts)
            )
    try:
        disk_free = shutil.disk_usage(DATA).free
    except OSError:
        disk_free = None
    return {
        "channels": channels,
        "activity_events": select("""SELECT id,channel_id,job_id,stage,message,created
                                      FROM activity_events ORDER BY id DESC LIMIT 120"""),
        "jobs": jobs,
        "recordings": recordings,
        "disk_free_bytes": disk_free,
        "clips": select("""SELECT clips.id,clips.job_id,clips.start,clips.duration,clips.score,
                                   clips.created,jobs.creator,jobs.platform,jobs.channel_id AS channel_id,jobs.title AS source_title,
                                   clips.title,clips.reason,clips.saved,clips.ordinal,
                                   clips.yt_title,clips.yt_description,clips.approval,clips.yt_video_id,
                                   SUBSTR(clips.edited_path,-20,16) AS edit_version,
                                   CASE WHEN clips.path LIKE '%ai_story_reel.mp4' THEN 2
                                        WHEN clips.path LIKE '%highlight_montage.mp4' THEN 1
                                        ELSE 0 END AS montage,
                                   clips.path LIKE '%quality_%.mp4' AS has_cut_list
                            FROM clips JOIN jobs ON clips.job_id=jobs.id ORDER BY clips.rowid DESC"""),
        "youtube": {"configured": bool(YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET),
                    "connected": bool(youtube_refresh_token()), "privacy": youtube_privacy(),
                    "uploads": dict(youtube_uploads),
                    "auto": {**auto_upload_settings(), "today": auto_upload_today()}},
        "reject_days": int(app_setting("reject_days", "0")),
        "upload_options": upload_options(),
        "logo": {"exists": LOGO_FILE.exists(), **logo_settings()},
        "caption_mode": app_setting("caption_mode", "watch"),
        "caption_per_day": int(app_setting("caption_per_day", "10")),
        "record_quality": app_setting("record_quality", "best"),
        "chat": {"mode": app_setting("chat_mode", "reactions"), "words": app_setting("chat_words", ACTION_WORDS),
                 "sound": app_setting("signal_sound", "1") == "1", "motion": app_setting("signal_motion", "1") == "1"},
        "config": {"youtube": bool(YT_KEY), "twitch": bool(TWITCH_ID and TWITCH_SECRET),
                   "twitch_chat_connected": twitch_chat_auth.connected,
                   "telegram": bool(TELEGRAM_TOKEN and TELEGRAM_CHAT),
                   "ffmpeg": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
                   "quality_ai": bool(GEMINI_API_KEY), "quality_max_windows": QUALITY_MAX_WINDOWS,
                   "quality_model": QUALITY_MODEL, "quality_fallback_model": QUALITY_FALLBACK_MODEL,
                   "interval_youtube_minutes": YOUTUBE_CHECK_SECONDS // 60,
                   "interval_twitch_seconds": TWITCH_CHECK_SECONDS,
                   "live_segment_seconds": LIVE_SEGMENT_SECONDS},
    }


@app.post("/api/twitch/chat/connect")
def connect_twitch_chat():
    try:
        return twitch_chat_auth.start()
    except TwitchChatError as exc:
        raise HTTPException(424, str(exc)) from exc


@app.post("/api/twitch/chat/finish")
def finish_twitch_chat():
    try:
        return twitch_chat_auth.poll()
    except TwitchChatError as exc:
        raise HTTPException(424, str(exc)) from exc


@app.post("/api/quality/check")
def test_gemini_connection():
    if not GEMINI_API_KEY:
        raise HTTPException(400, "Set GEMINI_API_KEY in .env and restart MomentRaid.")
    try:
        check_quality_connection(GEMINI_API_KEY, QUALITY_MODEL)
    except ProcessingError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"ok": True, "model": QUALITY_MODEL}


@app.post("/api/quality/check-video")
def test_gemini_video_review():
    if not GEMINI_API_KEY:
        raise HTTPException(400, "Set GEMINI_API_KEY in .env and restart MomentRaid.")
    try:
        model = check_quality_video(GEMINI_API_KEY, GeminiReviewModels(QUALITY_MODEL, QUALITY_FALLBACK_MODEL))
    except ProcessingError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"ok": True, "model": model}


@app.post("/api/demo/live")
def demo_live_from_saved_upload():
    """Demo real incremental live-chunk processing with an owned prior upload.

    No external stream or platform request is made.
    """
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise HTTPException(503, "FFmpeg is required for the live demo")
    source = None
    name = ""
    for job in select("SELECT id,recording,title FROM jobs WHERE platform='upload' AND status='done' ORDER BY rowid DESC LIMIT 35"):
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
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT recording FROM jobs WHERE id=? AND status='done'", (job["id"],)).fetchone()
        if existing is None or existing["recording"] != job["recording"] or not source.is_file():
            raise HTTPException(409, "That recording was removed. Choose another source video.")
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
                rights: bool = Form(False), layout: str = Form("blur"),
                facecam: str = Form(DEFAULT_FACECAM), quality_ai: bool = Form(False),
                facecam_crop: str = Form(""), gameplay_crop: str = Form(""),
                chat_reactions: bool = Form(False), panel_offsets: str = Form("")):
    if not rights:
        raise HTTPException(400, "Confirm you have permission to record and reuse this creator's content")
    if chat_reactions and (platform != "twitch" or quality_ai):
        raise HTTPException(400, "Choose Twitch and turn Gemini off to use chat reactions.")
    validate_clip_settings(layout, facecam, quality_ai)
    crop = encode_framing(parse_facecam_crop(facecam_crop))
    require_reel_facecam(layout, crop)
    game = encode_framing(parse_facecam_crop(gameplay_crop, gameplay=True))
    placement = encode_framing(parse_panel_offsets(panel_offsets))
    try:
        handle = parse_creator(platform, creator)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if platform == "youtube" and not YT_KEY:
        raise HTTPException(400, "YouTube monitoring needs YOUTUBE_API_KEY in .env")
    if platform == "twitch" and not (TWITCH_ID and TWITCH_SECRET):
        raise HTTPException(400, "Twitch monitoring needs TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET")
    if platform == "youtube" and handle.startswith("https://"):
        try:
            handle = youtube_channel_for_video(handle)
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
    channel_id = uuid.uuid4().hex[:16]
    try:
        modify("""INSERT INTO channels(id,platform,handle,rights,layout,facecam,quality_ai,facecam_crop,
                                       gameplay_crop,chat_reactions,panel_offsets)
                  VALUES(?,?,?,1,?,?,?,?,?,?,?)""",
               (channel_id, platform, handle, layout, facecam, int(quality_ai), crop, game,
                int(chat_reactions), placement))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "This creator is already being monitored") from None
    record_activity(channel_id, None, "monitoring_added", "Creator added to Watchlist.")
    watcher_wakeup.set()
    return {"ok": True, "creator": handle}


@app.post("/api/channels/{channel_id}/settings")
def update_channel_settings(channel_id: str, layout: str | None = Form(None),
                            facecam: str | None = Form(None), quality_ai: bool | None = Form(None),
                            chat_reactions: bool | None = Form(None),
                            panel_offsets: str | None = Form(None),
                            facecam_crop: str | None = Depends(facecam_settings_field),
                            gameplay_crop: str | None = Depends(gameplay_settings_field)):
    validate_clip_settings(layout if layout is not None else "blur",
                           facecam if facecam is not None else DEFAULT_FACECAM, quality_ai is True)
    crop = None if facecam_crop is None else encode_framing(parse_facecam_crop(facecam_crop))
    game = None if gameplay_crop is None else encode_framing(parse_facecam_crop(gameplay_crop, gameplay=True))
    placement = None if panel_offsets is None else encode_framing(parse_panel_offsets(panel_offsets))
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        saved = db.execute("SELECT platform,layout,facecam_crop FROM channels WHERE id=?", (channel_id,)).fetchone()
        if not saved:
            raise HTTPException(404, "Creator not found")
        require_reel_facecam(layout if layout is not None else saved["layout"],
                            crop if crop is not None else saved["facecam_crop"])
        if chat_reactions and (saved["platform"] != "twitch" or quality_ai is True):
            raise HTTPException(400, "Choose Twitch and turn Gemini off to use chat reactions.")
        if chat_reactions:
            quality_ai = False
        elif quality_ai:
            chat_reactions = False
        db.execute("""UPDATE channels SET layout=COALESCE(?,layout),facecam=COALESCE(?,facecam),
                      facecam_crop=COALESCE(?,facecam_crop),gameplay_crop=COALESCE(?,gameplay_crop),
                      panel_offsets=COALESCE(?,panel_offsets),
                      quality_ai=COALESCE(?,quality_ai),chat_reactions=COALESCE(?,chat_reactions) WHERE id=?""",
                   (layout, facecam, crop, game, placement, quality_ai, chat_reactions, channel_id))
    return {"ok": True}


@app.get("/api/channels/{channel_id}/facecam-preview")
def preview_channel_facecam(channel_id: str, frame: int = 0):
    try:
        jpeg = channel_facecam_preview(connect, CHUNKS, channel_id, frame)
    except PreviewError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/creator-preview")
def preview_live_creator(platform: str, creator: str = Query(max_length=512), refresh: bool = False):
    try:
        handle = parse_creator(platform, creator)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        jpeg = get_creator_live_thumbnail(platform, handle, refresh=refresh)
    except ThumbnailError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except PlatformAPIError as exc:
        raise HTTPException(429 if exc.status == 429 else 502, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc
    if jpeg is None:
        raise HTTPException(404, "No live preview is available. Try when the creator is live, or use a saved image or video.")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/channels/{channel_id}/check")
def check_now(channel_id: str, restart: bool = Form(False)):
    run_channel_check(channel_id, manual=True, restart=restart, background=True)
    return {"ok": True, "message": "Checking for a live broadcast to restart capture." if restart
            else "Checking in the background"}


def set_channel_monitoring(channel_id: str, active: bool | None = None) -> bool:
    with check_lock:
        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT active FROM channels WHERE id=?", (channel_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "Creator is no longer in the Watchlist.")
            previous = bool(row["active"])
            active = not previous if active is None else active
            if active != previous:
                db.execute("UPDATE channels SET active=?,next_check=0 WHERE id=?", (active, channel_id))
        if not active:
            stop_live_jobs_for_channel(channel_id)
        if active != previous:
            stage = "resumed" if active else "paused"
            record_activity(channel_id, None, stage, f"Creator monitoring {stage}.")
    if active:
        watcher_wakeup.set()
    return active


def remove_monitored_channel(channel_id: str) -> bool:
    with check_lock:
        removed = modify("DELETE FROM channels WHERE id=?", (channel_id,)) > 0
        stop_live_jobs_for_channel(channel_id)
    return removed


class CreatorAction(BaseModel):
    channel_id: str = Field(min_length=1)
    action: Literal["pause", "resume", "remove"]


@app.post("/api/channels/actions")
def control_creator(request: CreatorAction):
    if request.action == "remove":
        return {"ok": True, "removed": remove_monitored_channel(request.channel_id)}
    return {"ok": True, "active": set_channel_monitoring(request.channel_id, request.action == "resume")}


@app.post("/api/channels/{channel_id}/toggle")
def toggle_channel(channel_id: str):
    return {"ok": True, "active": set_channel_monitoring(channel_id)}


@app.delete("/api/channels/{channel_id}")
def delete_channel(channel_id: str):
    if not remove_monitored_channel(channel_id):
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
    record_job_activity(job_id, "stop_requested", "Stop requested. Terminating capture.")
    modify("UPDATE jobs SET status='stopping',error='Stop requested by user' WHERE id=? AND status NOT IN ('done','failed','cancelled')",
           (job_id,))
    return {"ok": True, "job_id": job_id, "status": "stopping",
            "message": "Stop requested. Recording is being terminated; active renders may take longer to finish."}


@app.post("/api/upload")
def upload_video(file: UploadFile = File(...), rights: bool = Form(False),
                 mode: str = Form("auto"), start: float = Form(0), end: float = Form(0),
                 layout: str = Form("blur"), focus: float = Form(50),
                 headline: str = Form(""), facecam: str = Form(DEFAULT_FACECAM),
                 quality_ai: bool = Form(False), facecam_crop: str = Form(""),
                 gameplay_crop: str = Form("")):
    if not rights:
        raise HTTPException(400, "Confirm this video is yours or licensed for editing")
    if mode not in ("auto", "manual", "montage"):
        raise HTTPException(400, "Select automatic or manual clipping mode")
    validate_clip_settings(layout, facecam, quality_ai, upload=True)
    crop = parse_facecam_crop(facecam_crop)
    require_reel_facecam(layout, crop)
    game = parse_facecam_crop(gameplay_crop, gameplay=True)
    if quality_ai and mode == "manual":
        raise HTTPException(400, "Gemini selection is only available with automatic clipping")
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
        if file.size and file.size > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Maximum upload is 2 GB")
        require_upload_space(file.size or 0)
        with path.open("wb") as output:
            while chunk := file.file.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "Maximum upload is 2 GB")
                require_upload_space(len(chunk))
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
        with closing(connect()) as db, db:
            db.execute("""INSERT INTO jobs(id,creator,platform,title,status,started,recording,stream_id,
                                           layout,facecam,quality_ai,facecam_crop,gameplay_crop,
                                           quality_status,quality_message)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (job_id, Path(name).stem[:70], "upload", Path(name).name, "queued",
                        utcnow(), str(path), mode, layout, facecam, int(quality_ai),
                        encode_framing(crop), encode_framing(game), "waiting" if quality_ai else "",
                        "Waiting for video review." if quality_ai else ""))
        if mode == "manual":
            processor = safe_process_manual_job
            args = (job_id, path, Path(name).stem[:30], start, end, layout, focus, headline, facecam, crop, game)
        elif mode == "montage" or quality_ai:
            processor = safe_process_montage_job
            args = (job_id, path, Path(name).stem[:30], layout, focus, headline, facecam, quality_ai, crop, game)
        else:
            processor = safe_process_job
            args = (job_id, path, Path(name).stem[:30], layout, focus, headline, facecam, crop, game)
        queue_upload(processor, args)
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
    require_upload_space(len(body))
    with destination.open("xb") as handle:
        handle.write(body)
    return {"ok": True, "index": index}


@app.post("/api/upload/complete")
def upload_complete(session: str = Form(...), total: int = Form(...),
                    filename: str = Form(...), rights: bool = Form(False),
                    mode: str = Form("auto"), start: float = Form(0), end: float = Form(0),
                    layout: str = Form("auto"), focus: float = Form(50),
                    headline: str = Form(""), facecam: str = Form(DEFAULT_FACECAM),
                    quality_ai: bool = Form(False), facecam_crop: str = Form(""),
                    gameplay_crop: str = Form("")):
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
        size = sum(part.stat().st_size for part in parts)
        if size > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Maximum upload is 2 GB")
        require_upload_space(size)
        with joined.open("wb") as output:
            for part in parts:
                with part.open("rb") as input_stream:
                    shutil.copyfileobj(input_stream, output)
        with joined.open("rb") as src:
            assembled = UploadFile(filename=filename, file=src, size=size)
            return upload_video(file=assembled, rights=rights, mode=mode, start=start,
                                end=end, layout=layout, focus=focus, headline=headline,
                                facecam=facecam, quality_ai=quality_ai, facecam_crop=facecam_crop,
                                gameplay_crop=gameplay_crop)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


class ClipSelection(BaseModel):
    ids: list[str] = Field(min_length=1)
    action: Literal["save", "unsave", "delete"]


@app.post("/api/clips/selection")
def update_clip_selection(selection: ClipSelection):
    ids = list(dict.fromkeys(selection.ids))
    completed = []
    errors = {}
    bytes_freed = 0
    if selection.action == "delete":
        for clip_id in ids:
            try:
                bytes_freed += delete_saved_clip(connect, CLIPS, clip_id)["bytes_freed"]
            except StorageError as exc:
                if exc.status != 404:
                    errors[clip_id] = str(exc)
                    continue
            completed.append(clip_id)
    else:
        saved = int(selection.action == "save")
        with closing(connect()) as db, db:
            for clip_id in ids:
                changed = db.execute("UPDATE clips SET saved=? WHERE id=?", (saved, clip_id)).rowcount
                if changed:
                    completed.append(clip_id)
                else:
                    errors[clip_id] = "Clip not found."
    return {"completed": completed, "errors": errors, "bytes_freed": bytes_freed}


def library_clip(clip_id: str) -> dict:
    rows = select("""SELECT clips.id,clips.job_id,clips.path,clips.edited_path,clips.edit_settings,clips.ordinal,
                            COALESCE(jobs.creator,'') AS creator
                     FROM clips LEFT JOIN jobs ON jobs.id=clips.job_id WHERE clips.id=?""", (clip_id,))
    if not rows:
        raise HTTPException(404, "Clip not found.")
    return rows[0]


def library_clip_file(clip: dict, *, original: bool = False) -> Path:
    root = CLIPS.resolve()
    choices = (clip["path"],) if original else (clip["edited_path"], clip["path"])
    for value in choices:
        if value:
            path = Path(value).resolve()
            if path.is_relative_to(root) and path.is_file():
                return path
    raise HTTPException(404, "Clip file is missing.")


def start_clip_task(clip_id: str, action: str, work) -> dict:
    with clip_tasks_lock:
        if any(task["status"] == "working" for task in clip_tasks.values()):
            raise HTTPException(409, "MomentRaid is already editing a clip. Try again when it finishes.")
        task = {"action": action, "status": "working"}
        clip_tasks[clip_id] = task
        clip_tasks.move_to_end(clip_id)
        if len(clip_tasks) > 64:
            clip_tasks.popitem(last=False)

    def run():
        try:
            result = {**task, "status": "done", **work()}
        except ProcessingError as exc:
            if exc.__cause__:  # the person sees a short message; the terminal gets the real reason
                print(f"Clip editor ({action}): {exc} Cause: {type(exc.__cause__).__name__}: {str(exc.__cause__)[:300]}", file=sys.stderr)
            result = {**task, "status": "error", "detail": str(exc)}
        except Exception as exc:
            print(f"Clip editor failed ({type(exc).__name__}).", file=sys.stderr)
            result = {**task, "status": "error", "detail": "The clip could not be processed. Check available disk space and try again."}
        with clip_tasks_lock:
            clip_tasks[clip_id] = result

    try:
        threading.Thread(target=run, daemon=True, name=f"clip-editor-{action}").start()
    except RuntimeError:
        with clip_tasks_lock:
            clip_tasks.pop(clip_id, None)
        raise HTTPException(503, "Could not start the clip editor. Try again.") from None
    return {"task": task}


@app.get("/api/clips/{clip_id}/editor")
def clip_editor_details(clip_id: str):
    with clip_tasks_lock:
        task = clip_tasks.get(clip_id)
    clip = library_clip(clip_id)
    return {"settings": json.loads(clip["edit_settings"]) if clip["edit_settings"] else ClipEdit(),
            "task": task}


@app.post("/api/clips/{clip_id}/subtitles", status_code=202)
def generate_clip_subtitles(clip_id: str):
    source = library_clip_file(library_clip(clip_id), original=True)

    def generate():
        subtitles = transcribe_clip(source, DATA / "speech_models")
        return {"subtitles": [cue.model_dump() for cue in subtitles]}

    return start_clip_task(clip_id, "subtitles", generate)


def publish_clip_edit(clip: dict, source: Path, edit: ClipEdit) -> dict:
    output = source.with_name(f"edited-{uuid.uuid4().hex}.mp4") if edit.changes_video() else None
    saved = False
    try:
        if output is not None:
            render_clip_edit(source, output, edit)
        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT path,edited_path FROM clips WHERE id=?", (clip["id"],)).fetchone()
            if not row or row["path"] != clip["path"]:
                raise ProcessingError("The clip was removed before the edit finished.")
            db.execute("UPDATE clips SET edited_path=?, edit_settings=? WHERE id=?",
                       (str(output) if output else "", edit.model_dump_json(), clip["id"]))
        saved = True
    finally:
        if output is not None and not saved:
            with suppress(OSError):
                output.unlink(missing_ok=True)
    if row["edited_path"]:
        previous = Path(row["edited_path"])
        if previous.parent == source.parent and re.fullmatch(r"edited-[0-9a-f]{32}\.mp4", previous.name):
            with suppress(OSError):
                previous.unlink(missing_ok=True)
    return {}


@app.post("/api/clips/{clip_id}/editor", status_code=202)
def save_clip_edit(clip_id: str, edit: ClipEdit):
    clip = library_clip(clip_id)
    source = library_clip_file(clip, original=True)
    if not source.is_relative_to(CLIPS.resolve() / clip["job_id"]):
        raise HTTPException(409, "The clip is outside its job's storage folder.")
    return start_clip_task(clip_id, "save", lambda: publish_clip_edit(clip, source, edit))


class CaptionEdit(BaseModel):
    title: str = Field(max_length=100)
    description: str = Field(max_length=5000)
    approval: Literal["", "approved", "rejected"] = ""


@app.post("/api/clips/{clip_id}/caption")
def save_caption(clip_id: str, body: CaptionEdit):
    library_clip(clip_id)
    # Rejecting starts the delete clock once; any other choice stops it.
    modify("""UPDATE clips SET yt_title=?, yt_description=?,
              rejected_at=CASE WHEN ?='rejected' THEN CASE WHEN approval='rejected' AND rejected_at!='' THEN rejected_at ELSE ? END ELSE '' END,
              approval=? WHERE id=?""",
           (body.title.strip(), body.description.strip(), body.approval, datetime.now(timezone.utc).isoformat(), body.approval, clip_id))
    return {"ok": True}


@app.post("/api/clips/{clip_id}/caption/generate")
def generate_caption(clip_id: str):
    library_clip(clip_id)
    error, notes = write_caption(clip_id, force=True)
    if error:
        raise HTTPException(502, error)
    row = select("SELECT yt_title,yt_description FROM clips WHERE id=?", (clip_id,))[0]
    return {"title": row["yt_title"], "description": row["yt_description"], "notes": notes}


@app.post("/api/youtube/login")
def youtube_login_start():
    youtube_ready()
    try:
        login = youtube.start_login(YOUTUBE_CLIENT_ID)
    except youtube.YouTubeError as exc:
        raise HTTPException(502, str(exc))
    youtube_login["device_code"] = login["device_code"]
    return {"url": login["verification_url"], "code": login["user_code"]}


@app.post("/api/youtube/login/check")
def youtube_login_check():
    youtube_ready()
    if "device_code" not in youtube_login:
        raise HTTPException(400, "Start the YouTube sign-in first.")
    try:
        token = youtube.check_login(YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, youtube_login["device_code"])
    except youtube.YouTubeError as exc:
        youtube_login.clear()
        raise HTTPException(502, str(exc))
    if token:
        YOUTUBE_TOKEN.write_text(token, encoding="utf-8")
        YOUTUBE_TOKEN.chmod(0o600)
        youtube_login.clear()
    return {"connected": bool(token)}


def upload_to_youtube(clip_id: str, path: Path, title: str, description: str, privacy: str = "") -> None:
    try:
        token = youtube.access_token(YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, youtube_refresh_token())
        with tempfile.TemporaryDirectory() as tmp:  # subtitles and logo go on a copy; the saved clip stays clean
            options = upload_options()
            if options["subtitles"]:
                cues = transcribe_clip(path, DATA / "speech_models")
                if cues:  # no speech: nothing to burn in
                    subtitled = Path(tmp) / "with-subtitles.mp4"
                    render_clip_edit(path, subtitled, ClipEdit(subtitles=cues, subtitle_position=options["subtitle_pos"]))
                    path = subtitled
            settings = logo_settings()
            if settings["on"] and LOGO_FILE.exists():
                stamped = Path(tmp) / "with-logo.mp4"
                logo.render(path, stamped, LOGO_FILE, settings)
                path = stamped
            video_id = youtube.upload(path, title, add_hashtags(description), privacy or youtube_privacy(), token)
        modify("UPDATE clips SET yt_video_id=? WHERE id=?", (video_id, clip_id))
        youtube_uploads.pop(clip_id, None)
    except (youtube.YouTubeError, ProcessingError) as exc:
        youtube_uploads[clip_id] = str(exc)
    except Exception as exc:  # The upload runs in a thread; report instead of dying silently.
        print(f"YouTube upload failed ({type(exc).__name__}).", file=sys.stderr)
        youtube_uploads[clip_id] = "The upload failed. Try again."


def upload_options() -> dict:
    return {"hashtags": app_setting("hashtags"), "subtitles": app_setting("upload_subtitles") == "1",
            "subtitle_pos": float(app_setting("subtitle_pos", "0.76"))}


def add_hashtags(description: str) -> str:
    """Append the always-on hashtags that the description does not already have (YouTube reads at most 15)."""
    tags = {}
    for word in re.split(r"[\s,]+", app_setting("hashtags")):
        if word.strip("#"):
            tags.setdefault(word.lstrip("#").lower(), "#" + word.lstrip("#"))
    new = [tag for key, tag in tags.items() if "#" + key not in description.lower()][:15]
    return f"{description.rstrip()}\n\n{' '.join(new)}".strip() if new else description


class UploadOptions(BaseModel):
    hashtags: str = Field("", max_length=300)
    subtitles: bool = False
    subtitle_pos: float = Field(.76, ge=.1, le=.9)  # height of the subtitles, as a fraction of the frame


@app.post("/api/upload/options")
def set_upload_options(body: UploadOptions):
    set_app_setting("hashtags", body.hashtags.strip())
    set_app_setting("upload_subtitles", "1" if body.subtitles else "0")
    set_app_setting("subtitle_pos", body.subtitle_pos)
    return upload_options()


LOGO_FILE = DATA / "logo.png"


class LogoSettings(BaseModel):
    on: bool = False
    x: float = Field(.85, ge=0, le=1)  # centre of the logo, as a fraction of the frame
    y: float = Field(.1, ge=0, le=1)
    size: float = Field(.2, ge=.05, le=.6)  # width as a fraction of the frame width
    opacity: float = Field(1, ge=.1, le=1)
    shape: Literal["square", "rounded", "circle"] = "square"


def logo_settings() -> dict:
    try:
        return LogoSettings(**json.loads(app_setting("logo", "{}"))).model_dump()
    except (ValueError, TypeError):
        return LogoSettings().model_dump()


@app.post("/api/logo")
def logo_upload(file: UploadFile = File(...)):
    try:
        logo.save_upload(file.file.read(logo.MAX_BYTES + 1), LOGO_FILE)
    except ProcessingError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True}


@app.put("/api/logo/settings")
def logo_save(body: LogoSettings):
    if body.on and not LOGO_FILE.exists():
        raise HTTPException(400, "Upload a logo first.")
    set_app_setting("logo", body.model_dump_json())
    return body


@app.delete("/api/logo")
def logo_delete():
    LOGO_FILE.unlink(missing_ok=True)
    set_app_setting("logo", LogoSettings().model_dump_json())
    return {"ok": True}


@app.get("/api/logo/image")
def logo_image(shape: Literal["square", "rounded", "circle"] = "square"):
    if not LOGO_FILE.exists():
        raise HTTPException(404, "No logo uploaded.")
    buffer = io.BytesIO()
    logo.shaped(LOGO_FILE, shape).save(buffer, "PNG")
    return Response(buffer.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})


class AutoUpload(BaseModel):
    enabled: bool
    min_score: float = Field(0.6, ge=0, le=1)
    per_day: int = Field(3, ge=1, le=20)
    privacy: Literal["private", "unlisted", "public"] = "private"


@app.post("/api/youtube/auto")
def youtube_auto(body: AutoUpload):
    set_app_setting("auto_upload", "1" if body.enabled else "0")
    set_app_setting("auto_min_score", body.min_score)
    set_app_setting("auto_per_day", body.per_day)
    set_app_setting("privacy", body.privacy)
    return {**auto_upload_settings(), "today": auto_upload_today()}


class Cleanup(BaseModel):
    reject_days: int = Field(0, ge=0, le=365)


@app.post("/api/cleanup")
def set_cleanup(body: Cleanup):
    set_app_setting("reject_days", body.reject_days)
    purge_rejected()
    return {"reject_days": body.reject_days}


ACTION_WORDS = "rob, steal, shoot, kill, car, cops, police, run, go go, jump, drive, do it, send it, kidnap, escape, grab"


def chat_words() -> str:
    return app_setting("chat_words", ACTION_WORDS) if app_setting("chat_mode") == "action" else ""


class ChatMode(BaseModel):
    mode: Literal["reactions", "action", "any"]
    words: str = Field(ACTION_WORDS, max_length=1000)
    sound: bool = True  # also clip moments where the stream gets much louder
    motion: bool = True  # also clip big changes on screen


@app.post("/api/chat/mode")
def set_chat_mode(body: ChatMode):
    set_app_setting("chat_mode", body.mode)
    set_app_setting("chat_words", body.words)
    set_app_setting("signal_sound", "1" if body.sound else "0")
    set_app_setting("signal_motion", "1" if body.motion else "0")
    return {"mode": body.mode, "words": body.words, "sound": body.sound, "motion": body.motion}


# Lower qualities keep a slow laptop or connection from falling behind live and dropping segments.
RECORD_QUALITY = {"best": "best", "720p60": "720p60,720p,best",
                  "720p30": "720p,720p60,best", "480p": "480p,360p,best"}


class RecordQuality(BaseModel):
    quality: Literal["best", "720p60", "720p30", "480p"]


@app.post("/api/recording/quality")
def set_record_quality(body: RecordQuality):
    set_app_setting("record_quality", body.quality)
    return {"quality": body.quality}


class CaptionMode(BaseModel):
    mode: Literal["watch", "text"]
    per_day: int = Field(10, ge=0, le=500)  # automatic captions per day; 0 = only when you press Write with AI


@app.post("/api/captions/mode")
def set_caption_mode(body: CaptionMode):
    set_app_setting("caption_mode", body.mode)
    set_app_setting("caption_per_day", body.per_day)
    return {"mode": body.mode, "per_day": body.per_day}


@app.post("/api/clips/{clip_id}/youtube")
def youtube_upload(clip_id: str):
    youtube_ready()
    clip = library_clip(clip_id)
    row = select("SELECT yt_title,yt_description,approval,yt_video_id FROM clips WHERE id=?", (clip_id,))[0]
    if not youtube_refresh_token():
        raise HTTPException(400, "Connect YouTube first.")
    if row["approval"] != "approved":
        raise HTTPException(400, "Approve the caption before uploading.")
    if row["yt_video_id"]:
        raise HTTPException(409, "This clip is already on YouTube.")
    path = library_clip_file(clip)  # before marking it busy, so a missing file cannot leave it stuck
    with control_lock:
        if youtube_uploads.get(clip_id) == "uploading":
            raise HTTPException(409, "This clip is already uploading.")
        youtube_uploads[clip_id] = "uploading"
    threading.Thread(target=upload_to_youtube, name="youtube-upload", daemon=True,
                     args=(clip_id, path, row["yt_title"], row["yt_description"])).start()
    return {"ok": True}


def publish_clip(clip_id: str, path: Path) -> None:
    """Write the caption if the clip has none, approve it, then upload."""
    row = select("SELECT yt_title,yt_description FROM clips WHERE id=?", (clip_id,))[0]
    if not row["yt_title"]:
        error, _ = write_caption(clip_id)
        if error:
            youtube_uploads[clip_id] = error
            return
        row = select("SELECT yt_title,yt_description FROM clips WHERE id=?", (clip_id,))[0]
    modify("UPDATE clips SET approval='approved', rejected_at='' WHERE id=?", (clip_id,))
    upload_to_youtube(clip_id, path, row["yt_title"], row["yt_description"])


@app.post("/api/clips/{clip_id}/publish")
def youtube_publish(clip_id: str):
    youtube_ready()
    clip = library_clip(clip_id)
    if not youtube_refresh_token():
        raise HTTPException(400, "Connect YouTube first.")
    if select("SELECT yt_video_id FROM clips WHERE id=?", (clip_id,))[0]["yt_video_id"]:
        raise HTTPException(409, "This clip is already on YouTube.")
    path = library_clip_file(clip)
    with control_lock:
        if youtube_uploads.get(clip_id) == "uploading":
            raise HTTPException(409, "This clip is already uploading.")
        youtube_uploads[clip_id] = "uploading"
    threading.Thread(target=publish_clip, name="youtube-publish", daemon=True, args=(clip_id, path)).start()
    return {"ok": True}


@app.delete("/api/clips/{clip_id}")
def remove_clip(clip_id: str):
    try:
        return delete_saved_clip(connect, CLIPS, clip_id)
    except StorageError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


def capture_active(job_id: str) -> bool:
    with control_lock:
        return job_id in capture_threads or bool(recorder_processes.get(job_id))


def prune_completed_source(job_id: str) -> None:
    if not DELETE_SOURCE_AFTER_EXPORT:
        return
    try:
        removed = delete_saved_recording(connect, UPLOADS, CHUNKS, job_id, capture_active=capture_active,
                                         only_with_clips=True)
        if removed["bytes_freed"]:
            record_job_activity(job_id, "source_retained_clips", "Source removed by the retention setting. Clips are available.")
    except (StorageError, sqlite3.Error) as exc:
        record_job_activity(job_id, "warning", f"Could not remove the source automatically. {exc}")


@app.delete("/api/jobs/{job_id}/recording")
def remove_recording(job_id: str):
    try:
        return delete_saved_recording(connect, UPLOADS, CHUNKS, job_id, capture_active=capture_active)
    except StorageError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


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
def clip_video(clip_id: str, original: bool = False):
    path = library_clip_file(library_clip(clip_id), original=original)
    return FileResponse(path, media_type="video/mp4", filename=path.name,
                        content_disposition_type="inline")


@app.get("/api/clips/{clip_id}/download")
def clip_download(clip_id: str):
    clip = library_clip(clip_id)
    path = library_clip_file(clip)
    creator = re.sub(r"[^\w-]+", "_", clip["creator"], flags=re.ASCII).strip("_")[:50] or "clip"
    job = re.sub(r"[^\w-]+", "_", clip["job_id"], flags=re.ASCII).strip("_")
    ordinal = f"{clip['ordinal']:02d}" if clip["ordinal"] else re.sub(r"[^a-zA-Z0-9_-]", "_", clip["id"])
    return FileResponse(path, filename=f"{creator}_{job}_{ordinal}.mp4", media_type="video/mp4")


if __name__ == "__main__":
    import uvicorn
    # Do not expose publicly without proper authentication and HTTPS proxy.
    uvicorn.run(app, host=os.getenv("MOMENTRAID_HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8000")))
