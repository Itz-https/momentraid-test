"""Exercise editor settings and library operations through the app API."""
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

import app as service


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(service, "stop_event", threading.Event())
    monkeypatch.setattr(service, "checking_channels", set())
    monkeypatch.setattr(service, "notification", lambda message: None)
    for name in ("UPLOADS", "UPLOAD_PARTS", "CLIPS", "CHUNKS"):
        directory = tmp_path / name.lower()
        directory.mkdir()
        monkeypatch.setattr(service, name, directory)
    # Start requests without the background watcher. Tests explicitly trigger
    # their own channel checks after substituting the provider response.
    client = TestClient(service.app)
    yield client
    client.close()


def editor_settings(row):
    return row["layout"], row["facecam"], bool(row["quality_ai"])


def finish_job(job_id):
    deadline = time.monotonic() + 8
    while True:
        job = service.select("SELECT * FROM jobs WHERE id=?", (job_id,))[0]
        if job["status"] in {"done", "failed", "cancelled"}:
            return job
        if time.monotonic() >= deadline:
            pytest.fail(f"Processing was still {job['status']} after 8 seconds")
        time.sleep(0.05)


def test_existing_watchlist_upgrades_and_jobs_keep_creator_settings(workspace, monkeypatch):
    monkeypatch.setattr(service, "GEMINI_API_KEY", "configured-key")
    with service.connect() as db:
        db.executescript("""
            CREATE TABLE channels (
                id TEXT PRIMARY KEY, platform TEXT NOT NULL, handle TEXT NOT NULL,
                channel_id TEXT DEFAULT '', active INTEGER DEFAULT 1, rights INTEGER NOT NULL,
                last_checked TEXT DEFAULT '', status TEXT DEFAULT 'waiting',
                error TEXT DEFAULT '', last_live_id TEXT DEFAULT '', next_check REAL DEFAULT 0,
                UNIQUE(platform, handle));
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, channel_id TEXT, creator TEXT NOT NULL,
                platform TEXT NOT NULL, stream_id TEXT DEFAULT '', stream_url TEXT DEFAULT '',
                title TEXT DEFAULT '', status TEXT NOT NULL, started TEXT, ended TEXT,
                error TEXT DEFAULT '', recording TEXT DEFAULT '');
            INSERT INTO channels(id, platform, handle, rights)
            VALUES('old-creator','twitch','old_creator',1);
            INSERT INTO jobs(id, channel_id, creator, platform, title, status)
            VALUES('old-job','old-creator','old_creator','twitch','Past broadcast','done');
        """)
    service.setup_db()
    service.setup_db()  # A second startup must preserve migrated records.
    overview = workspace.get("/api/overview").json()
    assert editor_settings(overview["channels"][0]) == ("blur", "top-left", False)
    assert editor_settings(overview["jobs"][0]) == ("blur", "top-left", False)

    updated = workspace.post("/api/channels/old-creator/settings", data={
        "layout": "split", "facecam": "bottom-right", "quality_ai": "true",
    })
    assert updated.status_code == 200, updated.text

    monkeypatch.setattr(service, "check_channel", lambda channel: {
        "id": "new-broadcast", "url": "https://www.twitch.tv/old_creator", "title": "New broadcast",
    })
    recording_started = threading.Event()
    monkeypatch.setattr(service, "record_job", lambda *args, **kwargs: recording_started.set())
    service.run_channel_check("old-creator")
    assert recording_started.wait(5)

    changed = workspace.post("/api/channels/old-creator/settings", data={
        "layout": "blur", "facecam": "top-left", "quality_ai": "true",
    })
    assert changed.status_code == 200, changed.text
    overview = workspace.get("/api/overview").json()
    assert editor_settings(overview["channels"][0]) == ("blur", "top-left", True)
    new_job = next(job for job in overview["jobs"] if job["stream_id"] == "new-broadcast")
    assert editor_settings(new_job) == ("split", "bottom-right", True)
    assert any(job["id"] == "old-job" and job["status"] == "done" for job in overview["jobs"])

    def revoke_quality_during_check(channel):
        assert channel["quality_ai"]
        changed = workspace.post("/api/channels/old-creator/settings", data={
            "layout": "split", "facecam": "top-right", "quality_ai": "false",
        })
        assert changed.status_code == 200, changed.text
        return {
            "id": "next-broadcast", "url": "https://www.twitch.tv/old_creator", "title": "Next broadcast",
        }

    recording_started.clear()
    service.modify("UPDATE channels SET next_check=0 WHERE id='old-creator'")
    monkeypatch.setattr(service, "check_channel", revoke_quality_during_check)
    service.run_channel_check("old-creator")
    assert recording_started.wait(5)
    next_job = service.select("SELECT * FROM jobs WHERE stream_id='next-broadcast'")[0]
    assert editor_settings(next_job) == ("split", "top-right", False)


def test_upload_split_settings_and_quality_opt_in(workspace, monkeypatch):
    service.setup_db()
    monkeypatch.setattr(service, "GEMINI_API_KEY", "")
    source = b"source video" * 150
    form = {"rights": "true", "mode": "montage", "layout": "split", "facecam": "bottom-right"}

    def upload(**options):
        return workspace.post("/api/upload", data={**form, **options},
                              files={"file": ("source.mp4", source, "video/mp4")})

    requires_key = upload(quality_ai="true")
    assert requires_key.status_code == 400, requires_key.text
    assert service.select("SELECT id FROM jobs") == []

    monkeypatch.setattr(service, "GEMINI_API_KEY", "configured-key")
    no_rights = upload(quality_ai="true", rights="false")
    assert no_rights.status_code == 400, no_rights.text
    assert service.select("SELECT id FROM jobs") == []
    render_calls = {}
    quality_calls = {}

    def fake_render(source, output, creator, **options):
        assert source.is_file()
        render_calls[output.name] = options

    def fake_quality(source, output, creator, api_key, **options):
        assert source.is_file()
        assert api_key == "configured-key"
        quality_calls[output.name] = options
        return []

    monkeypatch.setattr(service, "make_montage", fake_render)
    monkeypatch.setattr(service, "make_quality_highlights", fake_quality)
    local = upload()
    assert local.status_code == 200, local.text
    local_id = local.json()["job_id"]
    local_job = finish_job(local_id)
    assert local_job["status"] == "done", local_job["error"]
    assert editor_settings(local_job) == ("split", "bottom-right", False)
    assert render_calls[local_id]["layout"] == "split"
    assert render_calls[local_id]["facecam"] == "bottom-right"
    assert quality_calls == {}

    session = uuid.uuid4().hex
    chunk = workspace.post("/api/upload/chunk", data={"session": session, "index": "0", "total": "1"},
                           files={"chunk": ("0000.part", source, "application/octet-stream")})
    assert chunk.status_code == 200, chunk.text
    enhanced = workspace.post("/api/upload/complete", data={
        **form, "quality_ai": "true", "session": session, "total": "1", "filename": "source.mp4",
    })
    assert enhanced.status_code == 200, enhanced.text
    enhanced_id = enhanced.json()["job_id"]
    enhanced_job = finish_job(enhanced_id)
    assert enhanced_job["status"] == "done", enhanced_job["error"]
    assert "No complete highlights" in enhanced_job["error"]
    assert editor_settings(enhanced_job) == ("split", "bottom-right", True)
    assert quality_calls[enhanced_id]["layout"] == "split"
    assert quality_calls[enhanced_id]["facecam"] == "bottom-right"
    assert set(render_calls) == {local_id}
    assert service.select("SELECT id FROM clips WHERE job_id=?", (enhanced_id,)) == []


def test_quality_processing_failure_does_not_fall_back_to_local(workspace, monkeypatch):
    service.setup_db()
    monkeypatch.setattr(service, "GEMINI_API_KEY", "configured-key")
    fallback = threading.Event()

    def unavailable(*args, **kwargs):
        raise service.ProcessingError("Quality provider unavailable")

    monkeypatch.setattr(service, "make_quality_highlights", unavailable)
    monkeypatch.setattr(service, "make_highlights", lambda *args, **kwargs: fallback.set())
    result = workspace.post("/api/upload", data={"rights": "true", "mode": "auto", "quality_ai": "true"},
                            files={"file": ("source.mp4", b"source" * 200, "video/mp4")})
    assert result.status_code == 200, result.text
    job_id = result.json()["job_id"]
    job = finish_job(job_id)
    assert job["status"] == "failed"
    assert "Quality provider unavailable" in job["error"]
    assert not fallback.is_set()
    assert service.select("SELECT id FROM clips WHERE job_id=?", (job_id,)) == []


def test_library_deletes_clip_and_source_independently(workspace):
    service.setup_db()
    job_id = uuid.uuid4().hex[:16]
    clip_id = uuid.uuid4().hex[:16]
    recording_folder = service.CHUNKS / job_id
    recording_folder.mkdir()
    source = recording_folder / "full_stream.mkv"
    source.write_bytes(b"original recording")
    clip_folder = service.CLIPS / job_id
    clip_folder.mkdir()
    clip = clip_folder / "highlight.mp4"
    clip.write_bytes(b"finished vertical clip")
    service.modify("""INSERT INTO jobs(id, creator, platform, status, recording)
                      VALUES(?, 'creator', 'twitch', 'recording', ?)""", (job_id, str(source)))
    service.modify("""INSERT INTO clips(id, job_id, path, created) VALUES(?, ?, ?, 'NOW')""",
                   (clip_id, job_id, str(clip)))

    active = workspace.delete(f"/api/jobs/{job_id}/recording")
    assert active.status_code == 409, active.text
    assert source.is_file() and clip.is_file()

    remove_clip = workspace.delete(f"/api/clips/{clip_id}")
    assert remove_clip.status_code == 200, remove_clip.text
    assert not clip.exists()
    assert source.is_file()
    assert workspace.get(f"/api/clips/{clip_id}/download").status_code == 404

    service.modify("UPDATE jobs SET status='done' WHERE id=?", (job_id,))
    remove_recording = workspace.delete(f"/api/jobs/{job_id}/recording")
    assert remove_recording.status_code == 200, remove_recording.text
    assert not source.exists()
    overview = workspace.get("/api/overview").json()
    job = next(item for item in overview["jobs"] if item["id"] == job_id)
    assert job["status"] == "done"
    assert not any(item["id"] == clip_id for item in overview["clips"])
