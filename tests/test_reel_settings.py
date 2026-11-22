"""Verify reel layouts across settings, uploads, and live capture."""
import json
import subprocess
import sys
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

import app as service


CAMERA = [0.04, 0.05, 0.24, 0.25]
GAMEPLAY = [0.28, 0.08, 0.56, 0.78]
SOURCE = b"synthetic video bytes" * 100


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(service, "stop_event", threading.Event())
    monkeypatch.setattr(service, "checking_channels", set())
    monkeypatch.setattr(service, "notification", lambda message: None)
    for name in ("UPLOADS", "UPLOAD_PARTS", "CLIPS", "CHUNKS"):
        directory = tmp_path / name.lower()
        directory.mkdir()
        monkeypatch.setattr(service, name, directory)
    workspace = TestClient(service.app)  # Each test controls its own watcher.
    yield workspace
    workspace.close()


def wait_for(check, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    return None


def submit_upload(client, form, *, chunked):
    if not chunked:
        return client.post("/api/upload", data=form,
                           files={"file": ("source.mp4", SOURCE, "video/mp4")})
    session = uuid.uuid4().hex
    piece = client.post("/api/upload/chunk", data={"session": session, "index": "0", "total": "1"},
                        files={"chunk": ("0000.part", SOURCE, "application/octet-stream")})
    assert piece.status_code == 200, piece.text
    return client.post("/api/upload/complete", data={
        **form, "session": session, "total": "1", "filename": "source.mp4",
    })


def test_legacy_reel_preset_and_camera_crop_survive_gameplay_migration(client):
    with service.connect() as db:
        db.executescript("""
            CREATE TABLE channels (
                id TEXT PRIMARY KEY, platform TEXT NOT NULL, handle TEXT NOT NULL,
                channel_id TEXT DEFAULT '', active INTEGER DEFAULT 1, rights INTEGER NOT NULL,
                last_checked TEXT DEFAULT '', status TEXT DEFAULT 'waiting',
                error TEXT DEFAULT '', last_live_id TEXT DEFAULT '', next_check REAL DEFAULT 0,
                layout TEXT NOT NULL DEFAULT 'blur', facecam_crop TEXT NOT NULL DEFAULT '',
                UNIQUE(platform, handle));
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, channel_id TEXT, creator TEXT NOT NULL,
                platform TEXT NOT NULL, stream_id TEXT DEFAULT '', stream_url TEXT DEFAULT '',
                title TEXT DEFAULT '', status TEXT NOT NULL, started TEXT, ended TEXT,
                error TEXT DEFAULT '', recording TEXT DEFAULT '',
                layout TEXT NOT NULL DEFAULT 'blur', facecam_crop TEXT NOT NULL DEFAULT '');
        """)
        db.execute("""INSERT INTO channels(id,platform,handle,rights,layout,facecam_crop)
                      VALUES('old-creator','twitch','old_creator',1,'split',?)""", (json.dumps(CAMERA),))
        db.execute("""INSERT INTO jobs(id,channel_id,creator,platform,status,layout,facecam_crop)
                      VALUES('old-job','old-creator','old_creator','twitch','done','split',?)""",
                   (json.dumps(CAMERA),))
    service.setup_db()
    service.setup_db()
    overview = client.get("/api/overview").json()
    for row in (overview["channels"][0], overview["jobs"][0]):
        assert row["layout"] == "split"
        assert row["facecam_crop"] == CAMERA
        assert row["gameplay_crop"] is None
        assert row["panel_offsets"] is None


@pytest.mark.parametrize(("layout", "mode", "chunked", "processor"), [
    ("stack", "manual", False, "render_short"),
    ("overlay", "montage", True, "make_montage"),
])
def test_reel_upload_passes_independent_crops_to_editor(client, monkeypatch, layout, mode, chunked, processor):
    service.setup_db()
    monkeypatch.setattr(service, "ffprobe_duration", lambda source: 20)
    seen = {}

    def editor(*args, **options):
        seen.update(options)
        return []

    monkeypatch.setattr(service, processor, editor)
    form = {"rights": "true", "layout": layout, "mode": mode,
            "facecam_crop": json.dumps(CAMERA), "gameplay_crop": json.dumps(GAMEPLAY)}
    if mode == "manual":
        form.update(start="1", end="7", headline="The last-second save")

    invalid = submit_upload(client, {**form, "gameplay_crop": "[0.9, 0.3, 0.4, 0.4]"}, chunked=chunked)
    assert invalid.status_code == 400, invalid.text
    missing = submit_upload(client, {key: value for key, value in form.items() if key != "facecam_crop"},
                            chunked=chunked)
    assert missing.status_code == 400, missing.text
    assert service.select("SELECT id FROM jobs") == []

    uploaded = submit_upload(client, form, chunked=chunked)
    assert uploaded.status_code == 200, uploaded.text
    job_id = uploaded.json()["job_id"]

    def terminal_job():
        saved = next(job for job in client.get("/api/overview").json()["jobs"] if job["id"] == job_id)
        return saved if saved["status"] in {"done", "failed"} else None

    job = wait_for(terminal_job, timeout=6)
    assert job and job["status"] == "done", job
    assert job["layout"] == seen["layout"] == layout
    assert job["facecam_crop"] == list(seen["facecam_crop"]) == CAMERA
    assert job["gameplay_crop"] == list(seen["gameplay_crop"]) == GAMEPLAY
    assert seen.get("hook") == form.get("headline")


def test_creator_gameplay_crop_omission_preserves_and_empty_clears(client, monkeypatch):
    service.setup_db()
    monkeypatch.setattr(service, "TWITCH_ID", "test-id")
    monkeypatch.setattr(service, "TWITCH_SECRET", "test-secret")
    added = client.post("/api/channels", data={
        "platform": "twitch", "creator": "reel_creator", "rights": "true", "layout": "stack",
        "facecam_crop": json.dumps(CAMERA), "gameplay_crop": json.dumps(GAMEPLAY),
    })
    assert added.status_code == 200, added.text
    [creator] = client.get("/api/overview").json()["channels"]
    assert creator["layout"] == "stack"
    assert creator["gameplay_crop"] == GAMEPLAY
    path = f"/api/channels/{creator['id']}/settings"

    switch = client.post(path, data={"layout": "overlay"})
    assert switch.status_code == 200, switch.text
    bad = client.post(path, data={"layout": "stack", "gameplay_crop": "[0, 0, -1, 0.5]"})
    assert bad.status_code == 400, bad.text
    [saved] = client.get("/api/overview").json()["channels"]
    assert saved["layout"] == "overlay"
    assert saved["facecam_crop"] == CAMERA
    assert saved["gameplay_crop"] == GAMEPLAY

    clear = client.post(path, files={"gameplay_crop": (None, "")})
    assert clear.status_code == 200, clear.text
    [saved] = client.get("/api/overview").json()["channels"]
    assert saved["gameplay_crop"] is None
    assert saved["facecam_crop"] == CAMERA


def test_live_framing_change_and_gemini_opt_out_render_silent_reel(client, tmp_path, monkeypatch):
    service.setup_db()
    monkeypatch.setattr(service, "TWITCH_ID", "test-id")
    monkeypatch.setattr(service, "TWITCH_SECRET", "test-secret")
    monkeypatch.setattr(service, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(service, "QUALITY_MAX_WINDOWS", 4)
    monkeypatch.setattr(service, "LIVE_SEGMENT_SECONDS", 4)
    creator_name = "reel_creator"
    stream_url = "https://www.twitch.tv/reel_creator"
    monkeypatch.setattr(service, "twitch_live", lambda channel: {
        "id": "silent-broadcast", "url": stream_url, "title": "Synthetic silent broadcast",
    })
    initial_offsets = {"facecam": [.20, .15]}
    added = client.post("/api/channels", data={
        "platform": "twitch", "creator": creator_name, "rights": "true", "layout": "stack",
        "facecam_crop": json.dumps(CAMERA), "gameplay_crop": json.dumps(GAMEPLAY), "quality_ai": "true",
        "panel_offsets": json.dumps(initial_offsets),
    })
    assert added.status_code == 200, added.text
    [creator] = client.get("/api/overview").json()["channels"]
    assert creator["panel_offsets"] == initial_offsets

    reviews = []

    def no_quality_pick(source, output, name, key, **options):
        reviews.append(options)
        return []

    monkeypatch.setattr(service, "make_quality_highlights", no_quality_pick)
    framing = {}
    render_segment = service.render_live_segment

    def observe_segment(source, index, offset, output, name, **options):
        framing[index] = options
        # The first two segments exercise both paths. Leave the remaining
        # footage to the normal recording merge without extra test renders.
        if index < 2:
            return render_segment(source, index, offset, output, name, **options)

    monkeypatch.setattr(service, "render_live_segment", observe_segment)
    source = tmp_path / "silent.ts"
    subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=12:duration=16",
        "-c:v", "libx264", "-g", "12", "-sc_threshold", "0", "-pix_fmt", "yuv420p",
        "-an", "-f", "mpegts", "-muxrate", "600k", str(source),
    ], check=True, timeout=20)

    continued = tmp_path / "next-segment"
    closed = tmp_path / "end-broadcast"
    producer = """
from pathlib import Path
import sys
import time

source, continued, closed = map(Path, sys.argv[1:])
data = source.read_bytes()
first = int(len(data) * 0.45) // 188 * 188
second = int(len(data) * 0.73) // 188 * 188
for block, gate in [(data[:first], continued), (data[first:second], closed)]:
    sys.stdout.buffer.write(block)
    sys.stdout.buffer.flush()
    while not gate.exists():
        time.sleep(0.05)
sys.stdout.buffer.write(data[second:])
"""
    popen = subprocess.Popen
    connections = []

    def local_capture(command, *args, **kwargs):
        if list(command[1:3]) != ["-m", "streamlink"]:
            return popen(command, *args, **kwargs)
        assert stream_url in command
        process = popen([sys.executable, "-u", "-c", producer, str(source), str(continued), str(closed)],
                        *args, **kwargs)
        connections.append(process)
        return process

    monkeypatch.setattr(service.subprocess, "Popen", local_capture)
    service.run_channel_check(creator["id"])
    [job] = service.select("SELECT id,status FROM jobs")
    assert job["status"] == "recording"
    job_id = job["id"]

    def lookup_job():
        return service.select("SELECT * FROM jobs WHERE id=?", (job_id,))[0]

    def finished_job():
        saved = lookup_job()
        return saved if saved["status"] in {"done", "failed", "interrupted", "cancelled"} else None

    new_camera = [0.62, 0.08, 0.26, 0.24]
    new_gameplay = [0.12, 0.02, 0.78, 0.94]
    new_offsets = {"facecam": [-.3, .09], "gameplay": [.08, -.12]}
    try:
        assert wait_for(lambda: lookup_job()["quality_status"] == "no_highlight"), lookup_job()
        assert framing[0]["layout"] == "stack"
        assert list(framing[0]["facecam_crop"]) == CAMERA
        assert list(framing[0]["gameplay_crop"]) == GAMEPLAY
        assert len(reviews) == 1
        assert reviews[0]["panel_offsets"] == {"facecam": (.20, .15)}
        assert not service.select("SELECT id FROM clips WHERE job_id=?", (job_id,))
        assert connections[0].poll() is None

        changed = client.post(f"/api/channels/{creator['id']}/settings", data={
            "layout": "overlay", "facecam_crop": json.dumps(new_camera),
            "gameplay_crop": json.dumps(new_gameplay), "quality_ai": "false",
            "panel_offsets": json.dumps(new_offsets),
        })
        assert changed.status_code == 200, changed.text
        continued.touch()
        clips = wait_for(lambda: service.select("SELECT id FROM clips WHERE job_id=?", (job_id,)))
        assert clips, lookup_job()
        assert connections[0].poll() is None
        assert lookup_job()["status"] == "recording"
        assert framing[1]["layout"] == "overlay"
        assert list(framing[1]["facecam_crop"]) == new_camera
        assert list(framing[1]["gameplay_crop"]) == new_gameplay
        assert framing[1]["panel_offsets"] == {area: tuple(value) for area, value in new_offsets.items()}
        assert framing[1].get("quality_picker") is None
        assert len(reviews) == 1

        download = client.get(f"/api/clips/{clips[0]['id']}/download")
        assert download.status_code == 200, download.text
        video = tmp_path / "reel.mp4"
        video.write_bytes(download.content)
        result = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=codec_name,width,height", "-of", "json", str(video),
        ], check=True, capture_output=True, timeout=10)
        [stream] = json.loads(result.stdout)["streams"]
        assert stream["codec_name"] == "h264"
        assert stream["width"] * 16 == stream["height"] * 9
        reset = client.post(f"/api/channels/{creator['id']}/settings", data={"panel_offsets": "{}"})
        assert reset.status_code == 200, reset.text
        [saved] = client.get("/api/overview").json()["channels"]
        assert saved["panel_offsets"] is None
    finally:
        continued.touch()
        closed.touch()
        done = wait_for(finished_job)
        if not done:
            service.request_job_stop(job_id)

    assert done and done["status"] == "done", done
