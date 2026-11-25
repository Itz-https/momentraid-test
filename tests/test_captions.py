import sqlite3
from pathlib import Path

import pytest

import captions
from engine import ProcessingError


class Shared:  # captions closes its connection; keep one in-memory db alive across calls
    def __init__(self, conn): self.conn = conn
    def __getattr__(self, name): return getattr(self.conn, name)
    def close(self): pass
    def __enter__(self): return self.conn.__enter__()
    def __exit__(self, *a): return self.conn.__exit__(*a)


@pytest.fixture
def connect():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    for table in ("profile_cache", "trend_cache"):
        conn.execute(f"CREATE TABLE {table} (key TEXT PRIMARY KEY, value TEXT NOT NULL, fetched TEXT NOT NULL)")
    return lambda: Shared(conn)


class Reply:
    status_code = 200
    def json(self):  # a newer model: "thinking" arrives before the answer
        return {"candidates": [{"content": {"parts": [{"thought": True, "text": "hmm"}, {"text": '{"a": 1}'}]}}]}


def test_ask_ignores_thinking_parts(monkeypatch):
    monkeypatch.setattr(captions.requests, "post", lambda *a, **k: Reply())
    assert captions._ask("key", "m", "hi") == '{"a": 1}'


def test_creator_is_researched_once_then_reused(connect, monkeypatch):
    calls = []
    monkeypatch.setattr(captions, "_ask", lambda *a, **k: calls.append(a) or '{"known": true, "hashtags": ["CaseOh"]}')
    first = captions.get_profile(connect, "twitch", "CaseOh_", "key", "m", [])
    assert captions.get_profile(connect, "twitch", "caseoh_", "key", "m", []) == first and len(calls) == 1


def test_failed_research_is_noted_and_not_cached(connect, monkeypatch):
    def boom(*a, **k): raise captions.CaptionError("quota")
    monkeypatch.setattr(captions, "_ask", boom)
    notes = []
    assert captions.get_profile(connect, "twitch", "x", "key", "m", notes) == {}
    assert notes == ["Creator profile unavailable (quota)"]
    assert connect().execute("SELECT COUNT(*) FROM profile_cache").fetchone()[0] == 0


def test_trending_tags_are_looked_up_once_a_day(connect, monkeypatch):
    calls = []
    monkeypatch.setattr(captions, "_ask", lambda *a, **k: calls.append(k) or "#Shorts #GTA6 #fyp, #CaseOh")
    assert captions.trending_tags(connect, "CaseOh_", "GTA", "key", "m", []) == ["Shorts", "GTA6", "fyp", "CaseOh"]
    captions.trending_tags(connect, "caseoh_", "gta", "key", "m", [])
    assert len(calls) == 1 and calls[0]["search"] is True


def test_caption_comes_from_the_clip_game_and_trends(connect, monkeypatch):
    monkeypatch.setattr(captions, "_encode_preview", lambda *a, **k: None)
    monkeypatch.setattr(captions, "ffprobe_duration", lambda path: 35)
    monkeypatch.setattr(captions, "_request_review", lambda *a, **k: {
        "what_happens": "He falls", "game": "Grand Theft Auto V", "title": "He FELL " + "x" * 200,
        "description": "Chat lost it.", "hashtags": ["funny", "caseoh_"]})
    monkeypatch.setattr(captions, "trending_tags", lambda *a: ["fyp", "gaming", "viral", "extra"])
    models = type("M", (), {"primary": "m"})()
    title, description = captions.make_caption(Path("c.mp4"), {"hashtags": ["Streamer"]}, "caseoh_", "twitch",
                                               "Big stream", "chat reacted", "key", models, connect, [])
    assert len(title) == 100 and title.startswith("He FELL")
    assert description.endswith("#Shorts #caseoh_ #GrandTheftAutoV #fyp #gaming #viral #funny")
    assert "Clip from caseoh_'s twitch stream." in description and description.startswith("Chat lost it.")


def test_caption_error_when_gemini_cannot_watch_the_clip(connect, monkeypatch):
    monkeypatch.setattr(captions, "_encode_preview", lambda *a, **k: None)
    monkeypatch.setattr(captions, "ffprobe_duration", lambda path: 35)
    def refuse(*a, **k): raise ProcessingError("Gemini quota exceeded.")
    monkeypatch.setattr(captions, "_request_review", refuse)
    with pytest.raises(captions.CaptionError, match="quota"):
        captions.make_caption(Path("c.mp4"), {}, "x", "twitch", "", "", "key", None, connect, [])


def test_text_only_caption_never_sends_the_video(connect, monkeypatch, tmp_path):
    asked = []

    def fake_ask(api_key, model, prompt, **kwargs):
        asked.append((model, prompt))
        if kwargs.get("search"):
            return "#Trend1"
        return '{"what_happens": "x", "game": "", "title": "Chat went wild", "description": "Big moment.", "hashtags": ["Wild"]}'
    monkeypatch.setattr(captions, "_ask", fake_ask)
    monkeypatch.setattr(captions, "_encode_preview", lambda *a, **k: pytest.fail("video must not be encoded"))
    monkeypatch.setattr(captions, "_request_review", lambda *a, **k: pytest.fail("video must not be sent"))

    class Models:
        primary, fallback = "big", "small"
    title, description = captions.make_caption(tmp_path / "c.mp4", {}, "CaseOh_", "twitch", "stream", "7 chatters",
                                               "key", Models, connect, [], transcript="oh no he fell")
    assert title == "Chat went wild" and "#Wild" in description and "#Shorts" in description
    caption_call = next(call for call in asked if "oh no he fell" in call[1])
    assert caption_call[0] == "small" and "You cannot see the clip" in caption_call[1]
