from types import SimpleNamespace
import io
from PIL import Image
import subprocess
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

import app as service
from clip_editor import SubtitleCue


@pytest.fixture
def library(tmp_path, monkeypatch):
    clips = tmp_path / "clips"
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "library.sqlite3")
    monkeypatch.setattr(service, "CLIPS", clips)
    monkeypatch.setattr(service, "clip_tasks", service.OrderedDict())
    service.setup_db()
    service.modify("INSERT INTO jobs(id,creator,platform,status) VALUES('job','Creator','twitch','done')")
    folder = clips / "job"
    folder.mkdir(parents=True)

    def add(name):
        path = folder / f"{name}.mp4"
        service.modify("INSERT INTO clips(id,job_id,path,created) VALUES(?,'job',?,'2026-11-22 00:00:00 UTC')",
                       (name, str(path)))
        return path

    yield TestClient(service.app), add


def test_save_multiple_clips_and_delete_only_the_selection(library):
    client, add = library
    paths = {name: add(name) for name in ("one", "two", "keep")}
    for path in paths.values():
        path.write_bytes(b"clip")
    assert all(not clip["saved"] for clip in client.get("/api/overview").json()["clips"])
    saved = client.post("/api/clips/selection", json={"ids": ["one", "two", "one"], "action": "save"})
    assert saved.json()["completed"] == ["one", "two"]
    service.setup_db()
    overview = client.get("/api/overview").json()
    assert {clip["id"] for clip in overview["clips"] if clip["saved"]} == {"one", "two"}
    assert overview["disk_free_bytes"] >= 0
    assert client.post("/api/clips/selection", json={"ids": ["one"], "action": "unsave"}).json()["completed"] == ["one"]

    deleted = client.post("/api/clips/selection", json={"ids": ["one", "two"], "action": "delete"})
    assert deleted.json() == {"completed": ["one", "two"], "errors": {}, "bytes_freed": 8}
    assert not paths["one"].exists() and not paths["two"].exists()
    assert paths["keep"].is_file()
    assert [clip["id"] for clip in client.get("/api/overview").json()["clips"]] == ["keep"]


def editor_done(client, clip, action):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        result = client.get(f"/api/clips/{clip}/editor").json()
        task = result["task"]
        if task and task["status"] != "working":
            assert task["action"] == action and task["status"] == "done", task
            return result
        time.sleep(.04)
    pytest.fail("The clip editor task timed out.")


def rgb_frame(path, timestamp):
    data = subprocess.check_output([
        "ffmpeg", "-v", "error", "-ss", str(timestamp), "-i", str(path), "-frames:v", "1",
        "-threads:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ], timeout=15)
    return np.frombuffer(data, dtype=np.uint8).reshape(1280, 720, 3)


def test_clip_preview_settings_burn_subtitles_and_delete_both_exports(library, monkeypatch):
    client, add = library
    source = add("edit")
    subprocess.run([
        "ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "color=blue:s=90x160:r=15:d=2",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-threads:v", "2",
        "-c:a", "aac", "-shortest", str(source),
    ], check=True, timeout=15)
    cue = SubtitleCue(start=.25, end=.8, text="Final race starts now")
    monkeypatch.setattr(service, "transcribe_clip", lambda path, _: [cue])
    assert client.post("/api/clips/edit/subtitles").status_code == 202
    assert editor_done(client, "edit", "subtitles")["task"]["subtitles"] == [cue.model_dump()]

    legacy_cue = cue.model_dump(exclude={"color"})
    colored_cues = [
        {"start": .8, "end": 1.2, "text": "Ready to race?", "color": "#ffe066"},
        {"start": 1.2, "end": 1.85, "text": "Let's go!", "color": "#67e8f9"},
    ]
    edit = {"zoom": .8, "x": 0, "y": 0, "subtitle_position": .30, "subtitles": [legacy_cue, *colored_cues]}
    invalid_color = {**edit, "subtitles": [{**legacy_cue, "color": "transparent"}]}
    assert client.post("/api/clips/edit/editor", json=invalid_color).status_code == 422
    assert client.post("/api/clips/edit/editor", json=edit).status_code == 202
    assert editor_done(client, "edit", "save")["settings"] == {**edit, "subtitles": [cue.model_dump(), *colored_cues]}
    first = Path(service.library_clip("edit")["edited_path"])
    assert first.is_file()
    assert client.get("/api/clips/edit/video?original=true").content == source.read_bytes()
    assert client.get("/api/clips/edit/download").content == first.read_bytes()
    frame = rgb_frame(first, .6)
    assert frame[640, 10].max() < 50
    assert frame[640, 360, 2] > 190
    white = np.min(frame, axis=2) > 225
    assert white[350:425].sum() > 100
    assert not white[850:].any()
    red, green, blue = rgb_frame(first, 1.0)[350:425].transpose(2, 0, 1)
    assert ((red > 215) & (green > 175) & (blue < 155)).sum() > 100
    red, green, blue = rgb_frame(first, 1.4)[350:425].transpose(2, 0, 1)
    assert ((red < 165) & (green > 180) & (blue > 185)).sum() > 100

    assert client.post("/api/clips/edit/editor", json={"zoom": 1.2}).status_code == 202
    editor_done(client, "edit", "save")
    second = Path(service.library_clip("edit")["edited_path"])
    assert second.is_file() and not first.exists()
    response = client.delete("/api/clips/edit")
    assert response.status_code == 200
    assert response.json()["bytes_freed"] > 0
    assert not source.exists() and not second.exists()


def test_caption_button_approval_and_errors(library, monkeypatch):
    client, add = library
    add("cap").write_bytes(b"clip")
    monkeypatch.setattr(service, "GEMINI_API_KEY", "")
    assert client.post("/api/clips/cap/caption/generate").status_code == 502  # no key: say so, no fake caption
    monkeypatch.setattr(service, "GEMINI_API_KEY", "key")
    monkeypatch.setattr(service.captions, "get_profile", lambda *a: {})
    monkeypatch.setattr(service.captions, "make_caption", lambda *a: ("AI title", "AI text\n#Shorts"))
    written = client.post("/api/clips/cap/caption/generate")
    assert written.status_code == 200 and written.json()["title"] == "AI title"
    body = {"title": "My title", "description": "My text", "approval": "approved"}
    assert client.post("/api/clips/cap/caption", json=body).status_code == 200
    assert service.write_caption("cap") == ("", "")  # automatic run must not overwrite an edited caption
    clip = client.get("/api/overview").json()["clips"][0]
    assert (clip["yt_title"], clip["approval"]) == ("My title", "approved")
    client.post("/api/clips/cap/caption/generate")  # the button rewrites and clears the approval
    clip = client.get("/api/overview").json()["clips"][0]
    assert (clip["yt_title"], clip["approval"]) == ("AI title", "")
    def refuse(*a): raise service.captions.CaptionError("Gemini quota exceeded.")
    monkeypatch.setattr(service.captions, "make_caption", refuse)
    failed = client.post("/api/clips/cap/caption/generate")
    assert failed.status_code == 502 and "quota" in failed.json()["detail"]
    assert client.post("/api/clips/cap/caption", json={**body, "approval": "maybe"}).status_code == 422
    assert client.post("/api/clips/nope/caption", json=body).status_code == 404
    assert client.post("/api/clips/nope/caption/generate").status_code == 404


def test_youtube_upload_needs_approval_and_runs_once(library, monkeypatch):
    client, add = library
    add("up").write_bytes(b"clip")
    token = service.DB_PATH.parent / "yt.txt"
    monkeypatch.setattr(service, "YOUTUBE_TOKEN", token)
    monkeypatch.setattr(service, "youtube_uploads", {})
    monkeypatch.setattr(service, "YOUTUBE_CLIENT_ID", "id")
    monkeypatch.setattr(service, "YOUTUBE_CLIENT_SECRET", "secret")
    assert client.post("/api/clips/up/youtube").status_code == 400  # not connected
    token.write_text("refresh")
    assert client.post("/api/clips/up/youtube").status_code == 400  # not approved
    client.post("/api/clips/up/caption", json={"title": "T", "description": "D", "approval": "approved"})
    calls = []
    monkeypatch.setattr(service.youtube, "access_token", lambda *a: "tok")
    monkeypatch.setattr(service.youtube, "upload", lambda path, title, desc, privacy, tok: calls.append((title, privacy)) or "vid1")
    assert client.post("/api/clips/up/youtube").status_code == 200
    for _ in range(50):
        clip = client.get("/api/overview").json()
        if clip["clips"][0]["yt_video_id"]:
            break
        time.sleep(0.05)
    assert clip["clips"][0]["yt_video_id"] == "vid1" and calls == [("T", "private")]
    assert clip["youtube"]["uploads"] == {} and clip["youtube"]["connected"] is True
    assert client.post("/api/clips/up/youtube").status_code == 409  # already uploaded


def test_youtube_upload_failure_is_reported(library, monkeypatch):
    client, add = library
    add("bad").write_bytes(b"clip")
    token = service.DB_PATH.parent / "yt.txt"
    monkeypatch.setattr(service, "YOUTUBE_TOKEN", token)
    monkeypatch.setattr(service, "youtube_uploads", {})
    token.write_text("refresh")
    monkeypatch.setattr(service, "YOUTUBE_CLIENT_ID", "id")
    monkeypatch.setattr(service, "YOUTUBE_CLIENT_SECRET", "secret")
    client.post("/api/clips/bad/caption", json={"title": "T", "description": "D", "approval": "approved"})
    def refuse(*a): raise service.youtube.YouTubeError("YouTube's daily upload limit for this project is used up.")
    monkeypatch.setattr(service.youtube, "access_token", lambda *a: "tok")
    monkeypatch.setattr(service.youtube, "upload", refuse)
    assert client.post("/api/clips/bad/youtube").status_code == 200
    for _ in range(50):
        uploads = client.get("/api/overview").json()["youtube"]["uploads"]
        if uploads.get("bad") != "uploading":
            break
        time.sleep(0.05)
    assert "daily upload limit" in uploads["bad"]


def test_auto_upload_is_off_until_enabled_and_respects_score_and_daily_cap(library, monkeypatch):
    client, add = library
    for name in ("a1", "a2", "a3"):
        add(name).write_bytes(b"clip")
        service.modify("UPDATE clips SET yt_title='T', yt_description='D' WHERE id=?", (name,))
    monkeypatch.setattr(service, "youtube_uploads", {})
    monkeypatch.setattr(service, "YOUTUBE_CLIENT_ID", "id")
    monkeypatch.setattr(service, "YOUTUBE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(service, "youtube_refresh_token", lambda: "refresh")
    monkeypatch.setattr(service.youtube, "access_token", lambda *a: "tok")
    sent = []
    monkeypatch.setattr(service.youtube, "upload", lambda path, title, desc, privacy, tok: sent.append(privacy) or "vid")

    service.auto_upload("a1", 0.9)
    assert sent == []  # off by default
    saved = client.post("/api/youtube/auto", json={"enabled": True, "min_score": 0.7, "per_day": 1}).json()
    assert saved["enabled"] and saved["today"] == 0
    service.auto_upload("a1", 0.5)
    assert sent == []  # score too low
    service.auto_upload("a1", 0.9)
    assert sent == ["private"]  # strong clip, always private
    service.auto_upload("a2", 0.9)
    assert sent == ["private"]  # daily cap of 1 reached
    assert client.get("/api/overview").json()["youtube"]["auto"]["today"] == 1
    assert client.post("/api/youtube/auto", json={"enabled": True, "min_score": 2, "per_day": 1}).status_code == 422


def test_publish_writes_caption_then_uploads_with_chosen_privacy(library, monkeypatch):
    client, add = library
    add("pub").write_bytes(b"clip")
    token = service.DB_PATH.parent / "yt2.txt"
    token.write_text("refresh")
    monkeypatch.setattr(service, "YOUTUBE_TOKEN", token)
    monkeypatch.setattr(service, "youtube_uploads", {})
    monkeypatch.setattr(service, "YOUTUBE_CLIENT_ID", "id")
    monkeypatch.setattr(service, "YOUTUBE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(service.youtube, "access_token", lambda *a: "tok")
    sent = []
    monkeypatch.setattr(service.youtube, "upload", lambda path, title, desc, privacy, tok: sent.append((title, privacy)) or "v9")

    def fake_caption(clip_id, force=False):
        service.modify("UPDATE clips SET yt_title='AI title', yt_description='AI desc' WHERE id=?", (clip_id,))
        return "", ""
    monkeypatch.setattr(service, "write_caption", fake_caption)
    client.post("/api/youtube/auto", json={"enabled": False, "min_score": 0.6, "per_day": 3, "privacy": "unlisted"})
    assert client.post("/api/clips/pub/publish").status_code == 200  # no caption yet: written, approved, uploaded
    for _ in range(50):
        clip = client.get("/api/overview").json()["clips"][0]
        if clip["yt_video_id"]:
            break
        time.sleep(0.05)
    assert clip["yt_video_id"] == "v9" and clip["approval"] == "approved" and sent == [("AI title", "unlisted")]
    assert client.post("/api/clips/pub/publish").status_code == 409
    assert client.post("/api/youtube/auto", json={"enabled": True, "min_score": 0.6, "per_day": 3, "privacy": "secret"}).status_code == 422


def test_rejected_clips_are_deleted_after_the_chosen_days(library):
    client, add = library
    paths = {name: add(name) for name in ("old", "saved", "undone", "fresh", "approved")}
    for path in paths.values():
        path.write_bytes(b"clip")
    reject = lambda name: client.post(f"/api/clips/{name}/caption", json={"title": "", "description": "", "approval": "rejected"})
    for name in ("old", "saved", "undone", "fresh"):
        reject(name)
    client.post("/api/clips/approved/caption", json={"title": "T", "description": "D", "approval": "approved"})
    client.post("/api/clips/saved/caption", json={"title": "", "description": "", "approval": "rejected"})
    service.modify("UPDATE clips SET saved=1 WHERE id='saved'")
    client.post("/api/clips/undone/caption", json={"title": "", "description": "", "approval": ""})  # changed mind
    old = "2020-01-01T00:00:00+00:00"
    service.modify("UPDATE clips SET rejected_at=? WHERE id IN ('old','saved','fresh')", (old,))
    service.modify("UPDATE clips SET rejected_at='' WHERE id='fresh'")  # reject time unknown: kept
    service.purge_rejected()
    assert paths["old"].exists()  # setting is off
    assert client.post("/api/cleanup", json={"reject_days": 7}).json() == {"reject_days": 7}
    assert not paths["old"].exists()
    assert all(paths[name].exists() for name in ("saved", "undone", "fresh", "approved"))
    assert client.get("/api/overview").json()["reject_days"] == 7
    assert client.post("/api/cleanup", json={"reject_days": -1}).status_code == 422


def test_bad_privacy_value_in_env_falls_back_to_private(library, monkeypatch):
    monkeypatch.setattr(service, "YOUTUBE_PRIVACY", "private  # starting value only")
    assert service.youtube_privacy() == "private"
    monkeypatch.setattr(service, "YOUTUBE_PRIVACY", "unlisted")
    assert service.youtube_privacy() == "unlisted"


def test_caption_mode_setting_saves_and_rejects_unknown_values(library):
    client, _ = library
    assert client.get("/api/overview").json()["caption_mode"] == "watch"
    assert client.post("/api/captions/mode", json={"mode": "text"}).json() == {"mode": "text", "per_day": 10}
    assert client.get("/api/overview").json()["caption_mode"] == "text"
    assert client.post("/api/captions/mode", json={"mode": "other"}).status_code == 422


def test_text_mode_caption_uses_the_transcript_not_the_video(library, monkeypatch):
    client, add = library
    add("t1").write_bytes(b"clip")
    monkeypatch.setattr(service, "GEMINI_API_KEY", "key")
    monkeypatch.setattr(service, "transcribe_clip", lambda *a: [SimpleNamespace(text="no way")])
    monkeypatch.setattr(service.captions, "get_profile", lambda *a: {})
    seen = []
    monkeypatch.setattr(service.captions, "make_caption", lambda *a: seen.append(a[-1]) or ("Title", "Desc"))
    client.post("/api/captions/mode", json={"mode": "text"})
    assert service.write_caption("t1") == ("", "") and seen == ["no way"]
    client.post("/api/captions/mode", json={"mode": "watch"})
    service.write_caption("t1", force=True)
    assert seen[-1] is None


def test_logo_upload_settings_and_stamped_youtube_upload(library, monkeypatch, tmp_path):
    client, add = library
    monkeypatch.setattr(service, "LOGO_FILE", tmp_path / "logo.png")
    assert client.get("/api/overview").json()["logo"]["exists"] is False
    assert client.put("/api/logo/settings", json={"on": True}).status_code == 400  # nothing uploaded yet
    assert client.post("/api/logo", files={"file": ("a.txt", b"hello", "text/plain")}).status_code == 400
    buffer = io.BytesIO()
    Image.new("RGB", (50, 50), (0, 255, 0)).save(buffer, "PNG")
    assert client.post("/api/logo", files={"file": ("l.png", buffer.getvalue(), "image/png")}).status_code == 200
    assert client.get("/api/logo/image?shape=circle").headers["content-type"] == "image/png"
    assert client.put("/api/logo/settings", json={"on": True, "size": 5}).status_code == 422
    saved = client.put("/api/logo/settings", json={"on": True, "x": .2, "y": .9, "size": .3, "shape": "circle"}).json()
    assert saved["on"] and client.get("/api/overview").json()["logo"]["shape"] == "circle"

    add("lg").write_bytes(b"clip")
    token = tmp_path / "yt.txt"
    token.write_text("refresh")
    monkeypatch.setattr(service, "YOUTUBE_TOKEN", token)
    monkeypatch.setattr(service, "youtube_uploads", {})
    monkeypatch.setattr(service.youtube, "access_token", lambda *a: "tok")
    uploaded = []

    def fake_render(src, dest, logo_file, settings):
        dest.write_bytes(b"stamped")
        uploaded.append(("render", settings["shape"]))
    monkeypatch.setattr(service.logo, "render", fake_render)
    monkeypatch.setattr(service.youtube, "upload", lambda path, *a: uploaded.append(("upload", path.read_bytes())) or "v1")
    clip_path = service.library_clip_file(service.library_clip("lg"))
    service.upload_to_youtube("lg", clip_path, "T", "D")
    assert uploaded == [("render", "circle"), ("upload", b"stamped")] and clip_path.read_bytes() == b"clip"
    uploaded.clear()
    client.put("/api/logo/settings", json={"on": False})
    service.upload_to_youtube("lg", clip_path, "T", "D")
    assert uploaded == [("upload", b"clip")]  # off: the original goes up
    assert client.delete("/api/logo").status_code == 200 and not service.LOGO_FILE.exists()


def test_chat_mode_setting_saves_and_the_detector_uses_it(library):
    client, _ = library
    assert client.get("/api/overview").json()["chat"]["mode"] == "reactions"
    assert service.chat_words() == ""  # default: only laughing and shock
    assert client.post("/api/chat/mode", json={"mode": "action", "words": "rob, car"}).json()["mode"] == "action"
    assert service.chat_words() == "rob, car"
    assert client.get("/api/overview").json()["chat"] == {"mode": "action", "words": "rob, car", "sound": True, "motion": True}
    assert client.post("/api/chat/mode", json={"mode": "bad", "words": ""}).status_code == 422


def test_record_quality_setting_saves_and_rejects_unknown_values(library):
    client, _ = library
    assert client.get("/api/overview").json()["record_quality"] == "best"
    assert client.post("/api/recording/quality", json={"quality": "720p30"}).json() == {"quality": "720p30"}
    assert client.get("/api/overview").json()["record_quality"] == "720p30"
    assert client.post("/api/recording/quality", json={"quality": "4k"}).status_code == 422


from clip_editor import SubtitleCue


def test_upload_adds_hashtags_and_burns_subtitles_when_on(library, monkeypatch, tmp_path):
    client, add = library
    add("hs").write_bytes(b"clip")
    token = tmp_path / "yt2.txt"
    token.write_text("refresh")
    monkeypatch.setattr(service, "YOUTUBE_TOKEN", token)
    monkeypatch.setattr(service, "youtube_uploads", {})
    monkeypatch.setattr(service.youtube, "access_token", lambda *a: "tok")
    sent = []
    monkeypatch.setattr(service.youtube, "upload", lambda path, title, desc, privacy, tok: sent.append((path.read_bytes(), desc)) or "v1")
    cue = SubtitleCue(start=0, end=1, text="hi")
    monkeypatch.setattr(service, "transcribe_clip", lambda src, cache: [cue])

    def fake_render(src, dest, edit):
        assert edit.subtitle_position == .5
        dest.write_bytes(b"subbed")
    monkeypatch.setattr(service, "render_clip_edit", fake_render)
    path = service.library_clip_file(service.library_clip("hs"))
    saved = client.post("/api/upload/options", json={"hashtags": "gta6, #clipup #GTA6", "subtitles": True, "subtitle_pos": .5}).json()
    assert saved["subtitles"] and client.get("/api/overview").json()["upload_options"]["hashtags"] == "gta6, #clipup #GTA6"
    service.upload_to_youtube("hs", path, "T", "Nice clip")
    assert sent == [(b"subbed", "Nice clip\n\n#gta6 #clipup")]  # duplicate tag skipped, tags get a # prefix
    sent.clear()
    client.post("/api/upload/options", json={"hashtags": "", "subtitles": False})
    service.upload_to_youtube("hs", path, "T", "Nice clip #x")
    assert sent == [(b"clip", "Nice clip #x")]
    assert client.post("/api/upload/options", json={"subtitle_pos": 2}).status_code == 422


def test_daily_caption_cap(library):
    service.set_app_setting("caption_per_day", 2)
    assert [service.caption_slot() for _ in range(3)] == [True, True, False]
    service.set_app_setting("caption_per_day", 0)
    assert service.caption_slot() is False
    client, _ = library
    assert client.post("/api/captions/mode", json={"mode": "text", "per_day": 7}).json() == {"mode": "text", "per_day": 7}
    assert client.get("/api/overview").json()["caption_per_day"] == 7
    assert client.post("/api/chat/mode", json={"mode": "any", "sound": False}).json()["motion"] is True
    assert client.get("/api/overview").json()["chat"]["sound"] is False
