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


def test_new_clip_gets_a_caption_and_approval_is_saved(library, monkeypatch):
    client, add = library
    monkeypatch.setattr(service, "GEMINI_API_KEY", "")  # template fallback, no network
    add("cap")
    service.write_caption("cap")
    clip = client.get("/api/overview").json()["clips"][0]
    assert clip["yt_title"].startswith("Creator:") and "#Shorts #Creator" in clip["yt_description"]
    assert clip["approval"] == ""
    body = {"title": "My title", "description": "My text", "approval": "approved"}
    assert client.post("/api/clips/cap/caption", json=body).status_code == 200
    clip = client.get("/api/overview").json()["clips"][0]
    assert (clip["yt_title"], clip["approval"]) == ("My title", "approved")
    service.write_caption("cap")  # must not overwrite a caption that already exists
    assert client.get("/api/overview").json()["clips"][0]["yt_title"] == "My title"
    assert client.post("/api/clips/cap/caption", json={**body, "approval": "maybe"}).status_code == 422
    assert client.post("/api/clips/nope/caption", json=body).status_code == 404
