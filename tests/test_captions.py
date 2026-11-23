import sqlite3

import captions


def store():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("""CREATE TABLE creator_profiles (platform TEXT, creator TEXT, profile TEXT, researched TEXT,
                    PRIMARY KEY(platform, creator))""")
    connect = lambda: NoClose(conn)
    return conn, connect


class NoClose:  # closing() in get_profile would close the shared in-memory db
    def __init__(self, conn): self.conn = conn
    def __getattr__(self, name): return getattr(self.conn, name)
    def close(self): pass
    def __enter__(self): return self.conn.__enter__()
    def __exit__(self, *a): return self.conn.__exit__(*a)


def test_creator_is_researched_once_then_reused(monkeypatch):
    conn, connect = store()
    calls = []
    monkeypatch.setattr(captions, "_ask", lambda *a: calls.append(a) or {"known": True, "hashtags": ["IShowSpeed"]})
    first = captions.get_profile(connect, "twitch", "IShowSpeed", "key", "m")
    second = captions.get_profile(connect, "twitch", "ishowspeed", "key", "m")
    assert first == second and first["known"] and len(calls) == 1


def test_failed_research_is_not_cached(monkeypatch):
    conn, connect = store()
    def boom(*a): raise ValueError("quota")
    monkeypatch.setattr(captions, "_ask", boom)
    assert captions.get_profile(connect, "twitch", "x", "key", "m") == {}
    assert conn.execute("SELECT COUNT(*) FROM creator_profiles").fetchone()[0] == 0


def test_caption_uses_generated_text_with_shorts_tags(monkeypatch):
    monkeypatch.setattr(captions, "_ask", lambda *a: {
        "title": "He did WHAT?! " + "x" * 200, "description": "Chat lost it.", "hashtags": ["Speed", "fun time", "Speed"]})
    title, description = captions.make_caption({"known": True}, "speed", "twitch", "Big stream", "chat reacted", "key", "m")
    assert len(title) == 100
    assert description.endswith("#Shorts #speed #funtime") and "Clip from speed's twitch stream." in description


def test_caption_falls_back_to_a_template_without_gemini():
    title, description = captions.make_caption({"hashtags": ["Gaming"]}, "speed", "twitch", "Big stream", "chat reacted", "", "m")
    assert title == "speed: chat reacted" and "#Shorts #speed #Gaming" in description
