"""YouTube Shorts title, description and hashtags, tailored to the creator.

A creator is researched once; the saved profile is reused for every later clip, so a
second clip from the same creator costs one small text call (or none without a key).
"""
from __future__ import annotations

import json
import re
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Callable

import requests

from quality_editor import _MODELS_URL

PROFILE_DAYS = 30
# Serialises Gemini calls so five clips arriving together research a creator once, not five times.
lock = threading.Lock()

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
    "properties": {"title": {"type": "string"}, "description": {"type": "string"},
                   "hashtags": {"type": "array", "items": {"type": "string"}}},
    "required": ["title", "description", "hashtags"],
}


def _ask(api_key: str, model: str, prompt: str, schema: dict) -> dict:
    response = requests.post(
        f"{_MODELS_URL}/{model}:generateContent", headers={"x-goog-api-key": api_key.strip()},
        json={"contents": [{"parts": [{"text": prompt}]}],
              "generationConfig": {"maxOutputTokens": 1024, "responseMimeType": "application/json",
                                   "responseJsonSchema": schema}},
        timeout=(10, 45), allow_redirects=False)
    response.raise_for_status()
    return json.loads(response.json()["candidates"][0]["content"]["parts"][0]["text"])


def get_profile(connect: Callable, platform: str, creator: str, api_key: str, model: str) -> dict:
    """Saved profile if fresh, else research once. Returns {} when nothing is known (never raises)."""
    key = (platform, creator.lower())
    with closing(connect()) as db:
        row = db.execute("SELECT profile,researched FROM creator_profiles WHERE platform=? AND creator=?",
                         key).fetchone()
    saved = json.loads(row[0]) if row else {}
    if row and datetime.fromisoformat(row[1]) > datetime.now(timezone.utc) - timedelta(days=PROFILE_DAYS):
        return saved
    if not api_key:
        return saved
    prompt = (f"Who is the {platform} streamer/creator '{creator}'? Describe what they are known for, their content "
              "style, typical audience, tone and signature phrases, plus 5-8 relevant hashtags (no # sign). "
              "If you do not confidently recognise this creator, set known=false and leave the other fields empty. "
              "Do not guess or invent.")
    try:
        profile = _ask(api_key, model, prompt, _PROFILE_SCHEMA)
    except (requests.RequestException, KeyError, IndexError, ValueError):
        return saved  # Out of quota or offline: keep any old profile and try again on the next clip.
    with closing(connect()) as db, db:
        db.execute("INSERT OR REPLACE INTO creator_profiles(platform,creator,profile,researched) VALUES(?,?,?,?)",
                   (*key, json.dumps(profile), datetime.now(timezone.utc).isoformat()))
    return profile


def _tags(*groups) -> list[str]:
    seen: list[str] = []
    for tag in (t for group in groups for t in group):
        tag = re.sub(r"[^\w]", "", str(tag))
        if tag and tag.lower() not in {s.lower() for s in seen}:
            seen.append(tag)
    return seen


def make_caption(profile: dict, creator: str, platform: str, stream_title: str, reason: str,
                 api_key: str, model: str) -> tuple[str, str]:
    """(title, description). Falls back to a plain template if Gemini is missing or out of quota."""
    base = [creator]
    generated: dict = {}
    if api_key:
        prompt = ("Write a YouTube Shorts caption for a clip from this stream. Use ONLY the facts below; do not "
                  "invent events, quotes or names.\n"
                  f"Creator: {creator} ({platform}). Profile: {json.dumps(profile) if profile.get('known') else 'unknown'}.\n"
                  f"Stream title: {stream_title or 'unknown'}. Why it was picked: {reason or 'chat reacted strongly'}.\n"
                  "title: max 70 chars, curiosity hook, no hashtags, no clickbait lies. description: 1-2 sentences. "
                  "hashtags: 3-5 relevant ones, no # sign, no spaces.")
        try:
            generated = _ask(api_key, model, prompt, _CAPTION_SCHEMA)
        except (requests.RequestException, KeyError, IndexError, ValueError):
            generated = {}
    title = str(generated.get("title") or f"{creator}: {reason or stream_title or 'Stream highlight'}").strip()[:100]
    tags = _tags(base, generated.get("hashtags") or profile.get("hashtags") or [])[:5]
    description = (str(generated.get("description") or "").strip() + f"\n\nClip from {creator}'s {platform} stream.\n"
                   + " ".join("#" + t for t in ["Shorts", *tags])).strip()
    return title, description
