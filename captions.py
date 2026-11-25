"""YouTube Shorts title, description and hashtags for a clip.

Gemini watches (and hears) the clip itself, so the caption says what actually happens. It also
gets the creator's saved profile (researched once, reused 30 days) and trending hashtags
(looked up once a day per creator + game, with Google Search), so a second clip from the same
creator costs one clip review and no repeat research.
"""
from __future__ import annotations

import json
import re
import tempfile
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import requests

from engine import ProcessingError, ffprobe_duration
from quality_editor import _MODELS_URL, _check_gemini_status, _encode_preview, _request_review

PROFILE_DAYS = 30
TREND_HOURS = 24
# Serialises Gemini work so clips arriving together research a creator once, not once per clip.
lock = threading.Lock()


class CaptionError(Exception):
    """The message is safe to show to the person."""


_PROFILE_SCHEMA = {
    "type": "object",
    "properties": {
        "known": {"type": "boolean"}, "known_for": {"type": "string"}, "content_style": {"type": "string"},
        "audience": {"type": "string"}, "tone": {"type": "string"},
        "catchphrases": {"type": "array", "items": {"type": "string"}},
        "hashtags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["known", "known_for", "content_style", "audience", "tone", "catchphrases", "hashtags"],
}
_CAPTION_SCHEMA = {
    "type": "object",
    "properties": {
        "what_happens": {"type": "string"}, "game": {"type": "string"}, "title": {"type": "string"},
        "description": {"type": "string"}, "hashtags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["what_happens", "game", "title", "description", "hashtags"],
}


def _ask(api_key: str, model: str, prompt: str, *, schema: dict | None = None, search: bool = False) -> str:
    config: dict = {"maxOutputTokens": 4096}
    if schema:
        config |= {"responseMimeType": "application/json", "responseJsonSchema": schema}
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": config}
    if search:
        body["tools"] = [{"google_search": {}}]
    try:
        response = requests.post(f"{_MODELS_URL}/{model}:generateContent", headers={"x-goog-api-key": api_key.strip()},
                                 json=body, timeout=(10, 90), allow_redirects=False)
        _check_gemini_status(response.status_code, "lookup")
    except requests.RequestException:
        raise CaptionError("Could not reach Gemini.") from None
    except ProcessingError as exc:
        raise CaptionError(str(exc)) from None
    try:  # Newer models put their "thinking" in an earlier part; only the non-thought text is the answer.
        parts = response.json()["candidates"][0]["content"]["parts"]
        return "".join(part.get("text", "") for part in parts if not part.get("thought"))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise CaptionError("Gemini sent an empty answer.") from None


def _cached(connect: Callable, table: str, key: tuple, max_age: timedelta):
    with closing(connect()) as db:
        row = db.execute(f"SELECT value,fetched FROM {table} WHERE key=?", ("|".join(key),)).fetchone()
    if row and datetime.fromisoformat(row[1]) > datetime.now(timezone.utc) - max_age:
        return json.loads(row[0])
    return None


def _store(connect: Callable, table: str, key: tuple, value) -> None:
    with closing(connect()) as db, db:
        db.execute(f"INSERT OR REPLACE INTO {table}(key,value,fetched) VALUES(?,?,?)",
                   ("|".join(key), json.dumps(value), datetime.now(timezone.utc).isoformat()))


def get_profile(connect: Callable, platform: str, creator: str, api_key: str, model: str, notes: list) -> dict:
    """Saved profile if fresh, else researched once. {} when unknown or unavailable."""
    key = (platform, creator.lower())
    if (saved := _cached(connect, "profile_cache", key, timedelta(days=PROFILE_DAYS))) is not None:
        return saved
    prompt = (f"Who is the {platform} streamer/creator '{creator}'? Describe what they are known for, their content "
              "style, typical audience, tone and signature phrases, plus 5-8 relevant hashtags (no # sign). "
              "If you do not confidently recognise this creator, set known=false and leave the other fields empty. "
              "Do not guess or invent.")
    try:
        profile = json.loads(_ask(api_key, model, prompt, schema=_PROFILE_SCHEMA))
    except (CaptionError, ValueError) as exc:
        notes.append(f"Creator profile unavailable ({exc})")
        return {}
    _store(connect, "profile_cache", key, profile)
    return profile


def trending_tags(connect: Callable, creator: str, game: str, api_key: str, model: str, notes: list) -> list[str]:
    """Hashtags trending now for this creator and game; Google Search, cached per day."""
    key = (creator.lower(), game.lower())
    if (saved := _cached(connect, "trend_cache", key, timedelta(hours=TREND_HOURS))) is not None:
        return saved
    prompt = (f"Search the web. Which hashtags are trending right now on YouTube Shorts and TikTok for clips of the "
              f"streamer {creator}{' playing ' + game if game else ''}? Reply with only 5-8 hashtags separated by spaces.")
    try:
        tags = re.findall(r"#(\w+)", _ask(api_key, model, prompt, search=True))
    except CaptionError as exc:
        notes.append(f"Trending tags unavailable ({exc})")
        return []
    if tags:
        _store(connect, "trend_cache", key, tags)
    else:
        notes.append("Trending tags unavailable (no result)")
    return tags


def _tags(*groups) -> list[str]:
    seen: list[str] = []
    for tag in (t for group in groups for t in group):
        tag = re.sub(r"[^\w]", "", str(tag))
        if tag and tag.lower() not in {s.lower() for s in seen}:
            seen.append(tag)
    return seen


def make_caption(clip: Path, profile: dict, creator: str, platform: str, stream_title: str, reason: str,
                 api_key: str, models, connect: Callable, notes: list, transcript: str | None = None) -> tuple[str, str]:
    """(title, description). Raises CaptionError if Gemini cannot watch the clip.
    transcript=None: Gemini watches the clip. A string (even empty): text only, no video, which costs far fewer tokens."""
    prompt = (f"Write a YouTube Shorts caption for this clip from {creator}'s {platform} stream.\n"
              f"Creator profile: {json.dumps(profile) if profile.get('known') else 'unknown'}.\n"
              f"Stream title: {stream_title or 'unknown'}. Chat context: {reason or 'chat reacted strongly'}.\n"
              "Watch and listen to the clip. what_happens: one sentence on what actually happens. game: the game or "
              "activity on screen, or empty if unclear. title: max 70 chars, a hook about the real moment, in the "
              "creator's style, no hashtags, no clickbait lies. description: 1-2 sentences. hashtags: 3-5 relevant, "
              "no # sign. Use only what you see, hear or are told; never invent quotes or events.")
    if transcript is not None:
        prompt = prompt.replace("Watch and listen to the clip. ", "You cannot see the clip. ").replace(
            "game: the game or activity on screen, or empty if unclear.", "game: only if the stream title or speech names it, else empty.")
        prompt += f"\nWhat was said in the clip: {transcript[:700] or '(nothing clear)'}"
        try:
            out = json.loads(_ask(api_key, models.fallback or models.primary, prompt, schema=_CAPTION_SCHEMA))
        except ValueError:
            raise CaptionError("Gemini sent an unreadable answer.") from None
    else:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                preview = Path(tmp) / "clip.mp4"
                _encode_preview(clip, preview, 0, min(ffprobe_duration(clip), 60), fps=2, size=480)
                out = _request_review(preview, api_key, models, instructions="You write accurate, engaging short-video captions.",
                                      prompt=prompt, schema=_CAPTION_SCHEMA, fps=2, action="caption")
        except ProcessingError as exc:
            raise CaptionError(str(exc)) from None
    game = str(out.get("game") or "").strip()
    trends = trending_tags(connect, creator, game, api_key, models.primary, notes)
    tags = _tags([creator], [game] if game else [], trends[:3], out.get("hashtags") or [], profile.get("hashtags") or [])[:6]
    title = str(out.get("title") or "").strip()[:100] or f"{creator} stream highlight"
    description = (str(out.get("description") or "").strip() + f"\n\nClip from {creator}'s {platform} stream.\n"
                   + " ".join("#" + t for t in ["Shorts", *tags])).strip()
    return title, description
