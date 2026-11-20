"""Verify that local editing stays usable when cloud processing is removed."""
import json
import subprocess
import time
import uuid

import httpx
import pytest
import requests
from fastapi.testclient import TestClient

import app as service


@pytest.fixture
def local_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "jobs.sqlite3")
    for name in ("UPLOADS", "UPLOAD_PARTS", "CLIPS"):
        directory = tmp_path / name.lower()
        directory.mkdir()
        monkeypatch.setattr(service, name, directory)

    def block_http(*args, **kwargs):
        raise AssertionError("Local editing contacted an external HTTP service")

    monkeypatch.setattr(requests.sessions.Session, "request", block_http)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", block_http)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", block_http)
    service.setup_db()
    with TestClient(service.app) as client:
        yield client


def test_old_upload_mode_cannot_queue_processing(local_workspace):
    source = b"video data" * 200
    direct = local_workspace.post(
        "/api/upload",
        files={"file": ("source.mp4", source, "video/mp4")},
        data={"rights": "true", "mode": "ai", "ai_consent": "true"},
    )
    assert direct.status_code == 400, direct.text
    assert "mode" in direct.json()["detail"].lower()

    session = uuid.uuid4().hex
    chunk = local_workspace.post(
        "/api/upload/chunk",
        files={"chunk": ("0000.part", source, "application/octet-stream")},
        data={"session": session, "index": "0", "total": "1"},
    )
    assert chunk.status_code == 200, chunk.text
    complete = local_workspace.post("/api/upload/complete", data={
        "session": session, "total": "1", "filename": "source.mp4",
        "rights": "true", "mode": "ai", "ai_consent": "true",
    })
    assert complete.status_code == 400, complete.text
    assert "mode" in complete.json()["detail"].lower()
    assert service.select("SELECT id FROM jobs") == []
    assert list(service.UPLOADS.iterdir()) == []


def test_legacy_library_and_watchlist_survive_upgrade(local_workspace):
    clip_folder = service.CLIPS / "old-job"
    clip_folder.mkdir()
    clip = clip_folder / "ai_story_reel.mp4"
    clip.write_bytes(b"previously exported video data")
    cut_list = {"segments": [{"start": 2.5, "duration": 8.0}]}
    (clip_folder / "cut_list.json").write_text(json.dumps(cut_list), encoding="utf-8")

    # An older install might still contain the consent column and saved outputs
    # from a processing mode that is no longer offered.
    with service.connect() as db:
        columns = {column[1] for column in db.execute("PRAGMA table_info(channels)")}
        if "ai_consent" not in columns:
            db.execute("ALTER TABLE channels ADD COLUMN ai_consent INTEGER NOT NULL DEFAULT 0")
        db.execute("""INSERT INTO channels(id, platform, handle, rights, active, ai_consent)
                      VALUES('old-creator','twitch','old_creator',1,0,1)""")
        db.execute("""INSERT INTO jobs(id, creator, platform, stream_id, title, status)
                      VALUES('old-job','old_creator','upload','ai','old source','done')""")
        db.execute("""INSERT INTO clips(id, job_id, path, start, duration, score, created)
                      VALUES('old-clip','old-job',?,2.5,8,0.7,'NOW')""", (str(clip),))
    service.setup_db()

    overview = local_workspace.get("/api/overview").json()
    channel = next(item for item in overview["channels"] if item["id"] == "old-creator")
    assert channel["handle"] == "old_creator"
    assert "ai_consent" not in channel
    assert {"gemini", "live_ai_max_windows", "captions"}.isdisjoint(overview["config"])
    assert any(item["id"] == "old-clip" for item in overview["clips"])
    old_retry = local_workspace.post("/api/jobs/old-job/retry-ai", data={"consent": "true"})
    assert old_retry.status_code == 404
    for route in ("video", "download"):
        response = local_workspace.get(f"/api/clips/old-clip/{route}")
        assert response.status_code == 200, response.text
        assert response.content == clip.read_bytes()
    assert local_workspace.get("/api/clips/old-clip/cuts").json() == cut_list


def test_manual_upload_exports_vertical_mp4_with_no_http(local_workspace, tmp_path):
    source = tmp_path / "source.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=160x90:rate=12:duration=5", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", str(source),
    ], check=True, timeout=25)
    with source.open("rb") as handle:
        upload = local_workspace.post("/api/upload", files={"file": ("source.mp4", handle, "video/mp4")},
                                      data={"rights": "true", "mode": "manual", "start": "1", "end": "4",
                                            "layout": "focus", "focus": "45"})
    assert upload.status_code == 200, upload.text
    job_id = upload.json()["job_id"]
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        overview = local_workspace.get("/api/overview").json()
        job = next(item for item in overview["jobs"] if item["id"] == job_id)
        if job["status"] in ("done", "failed", "cancelled"):
            break
        time.sleep(0.1)
    assert job["status"] == "done", job.get("error")

    clip = next(item for item in overview["clips"] if item["job_id"] == job_id)
    assert clip["start"] == pytest.approx(1.0)
    assert clip["duration"] == pytest.approx(3.0)
    response = local_workspace.get(f"/api/clips/{clip['id']}/download")
    assert response.status_code == 200, response.text
    output = tmp_path / "short.mp4"
    output.write_bytes(response.content)
    metadata = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,width,height", "-of", "json", str(output),
    ], check=True, capture_output=True, timeout=10)
    assert json.loads(metadata.stdout)["streams"] == [{"codec_name": "h264", "width": 720, "height": 1280}]
