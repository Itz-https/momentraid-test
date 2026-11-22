"""Keep dashboard clip provenance and review state tied to saved job data."""
import base64
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as service
import quality_editor


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(service, "notification", lambda message: None)
    for name in ("UPLOADS", "CLIPS", "CHUNKS"):
        directory = tmp_path / name.lower()
        directory.mkdir()
        monkeypatch.setattr(service, name, directory)
    # Use HTTP routes without activating the background platform watcher.
    client = TestClient(service.app)
    yield client
    client.close()


def lookup_job(client, job_id):
    return next(job for job in client.get("/api/overview").json()["jobs"] if job["id"] == job_id)


def test_legacy_clip_keeps_its_source_and_real_saved_timing(dashboard):
    with service.connect() as db:
        db.executescript("""
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, channel_id TEXT, creator TEXT NOT NULL,
                platform TEXT NOT NULL, stream_id TEXT DEFAULT '', stream_url TEXT DEFAULT '',
                title TEXT DEFAULT '', status TEXT NOT NULL, started TEXT, ended TEXT,
                error TEXT DEFAULT '', recording TEXT DEFAULT '');
            CREATE TABLE clips (
                id TEXT PRIMARY KEY, job_id TEXT NOT NULL, path TEXT NOT NULL,
                start REAL DEFAULT 0, duration REAL DEFAULT 0, score REAL DEFAULT 0,
                created TEXT NOT NULL);
            INSERT INTO jobs(id,creator,platform,title,status,started)
            VALUES('saved-live','creator','twitch','Late-night ranked','done','2026-11-19 23:04:50 UTC'),
                  ('saved-upload','creator','upload','Session 7.mp4','done','2026-11-20 08:00:00 UTC');
            INSERT INTO clips(id,job_id,path,start,duration,score,created)
            VALUES('live-clip','saved-live','clips/highlight_montage.mp4',4321.75,26.4,0.8,
                   '2026-11-20 00:17:22 UTC'),
                  ('upload-clip','saved-upload','clips/manual_short.mp4',4.5,6,0,
                   '2026-11-20 08:01:00 UTC');
        """)
    service.setup_db()
    response = dashboard.get("/api/overview")
    assert response.status_code == 200, response.text
    overview = response.json()
    clips = {clip["id"]: clip for clip in overview["clips"]}
    live = clips["live-clip"]
    assert live["platform"] == "twitch"
    assert live["source_title"] == "Late-night ranked"
    assert live["created"] == "2026-11-20 00:17:22 UTC"
    assert live["start"] == 4321.75
    assert live["duration"] == 26.4
    assert clips["upload-clip"]["platform"] == "upload"
    assert clips["upload-clip"]["source_title"] == "Session 7.mp4"
    for job in overview["jobs"]:
        assert not job["quality_status"]
        assert not job["quality_message"]


@pytest.mark.parametrize(("outcome", "status"), [
    ("selected", "done"),
    ("no_highlight", "done"),
    ("error", "failed"),
])
def test_review_status_reports_worker_progress_not_just_key_configuration(dashboard, monkeypatch, outcome, status):
    service.setup_db()
    service.modify("""INSERT INTO jobs(id,creator,platform,title,status)
                      VALUES('local','creator','upload','Local clip','done')""")
    monkeypatch.setattr(service, "GEMINI_API_KEY", "")
    assert not dashboard.get("/api/overview").json()["config"]["quality_ai"]
    monkeypatch.setattr(service, "GEMINI_API_KEY", "configured-key")
    monkeypatch.setattr(service, "QUALITY_MODEL", "gemini-metadata-test")
    config = dashboard.get("/api/overview").json()["config"]
    assert config["quality_ai"]
    assert config["quality_model"] == "gemini-metadata-test"
    assert not lookup_job(dashboard, "local")["quality_status"]

    review_started = threading.Event()
    finish_review = threading.Event()

    def review(source, output, creator, api_key, *, on_clip, **options):
        assert source.is_file()
        assert api_key == "configured-key"
        review_started.set()
        if not finish_review.wait(5):
            raise TimeoutError("The review test did not release the picker")
        if outcome == "error":
            raise service.ProcessingError("Gemini review service unavailable")
        if outcome == "no_highlight":
            return []
        output.mkdir()
        clip = output / "quality_01.mp4"
        clip.write_bytes(b"test video output")
        item = {"path": str(clip), "start": 3, "length": 8, "score": 0.8,
                "title": "A full highlight", "reason": "The action concludes in frame"}
        on_clip(item)
        return [item]

    monkeypatch.setattr(service, "make_quality_highlights", review)
    upload = dashboard.post(
        "/api/upload",
        files={"file": ("source.mp4", b"test source" * 100, "video/mp4")},
        data={"rights": "true", "mode": "montage", "quality_ai": "true"},
    )
    assert upload.status_code == 200, upload.text
    job_id = upload.json()["job_id"]
    try:
        assert review_started.wait(5), "The review worker never called the picker"
        reviewing = lookup_job(dashboard, job_id)
        assert reviewing["status"] == "analyzing"
        assert reviewing["quality_status"] == "reviewing"
    finally:
        finish_review.set()

    deadline = time.monotonic() + 5
    while True:
        finished = lookup_job(dashboard, job_id)
        if finished["status"] in {"done", "failed"} or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    assert finished["status"] == status, finished.get("error")
    assert finished["quality_status"] == outcome
    assert finished["quality_message"]
    if outcome == "error":
        assert finished["error"] == finished["quality_message"] == "Gemini review service unavailable"
    clips = dashboard.get("/api/overview").json()["clips"]
    assert any(clip["job_id"] == job_id for clip in clips) == (outcome == "selected")


def test_connection_check_distinguishes_missing_key_and_provider_failure(dashboard, monkeypatch):
    calls = []

    def check(key, model):
        calls.append((key, model))
        if len(calls) == 2:
            raise service.ProcessingError("Provider is unavailable")

    monkeypatch.setattr(service, "check_quality_connection", check)
    monkeypatch.setattr(service, "QUALITY_MODEL", "gemini-metadata-test")
    monkeypatch.setattr(service, "GEMINI_API_KEY", "")
    missing = dashboard.post("/api/quality/check")
    assert missing.status_code == 400, missing.text
    assert not calls

    monkeypatch.setattr(service, "GEMINI_API_KEY", "configured-key")
    ready = dashboard.post("/api/quality/check")
    assert ready.status_code == 200, ready.text
    assert ready.json() == {"ok": True, "model": "gemini-metadata-test"}
    assert calls == [("configured-key", "gemini-metadata-test")]

    failed = dashboard.post("/api/quality/check")
    assert failed.status_code == 502, failed.text
    assert failed.json()["detail"] == "Provider is unavailable"
    assert "configured-key" not in failed.text


def test_video_review_connection_check_sends_generated_clip_to_backup(dashboard, monkeypatch, tmp_path):
    monkeypatch.setattr(service, "GEMINI_API_KEY", "")
    assert dashboard.post("/api/quality/check-video").status_code == 400
    monkeypatch.setattr(service, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(service, "QUALITY_MODEL", quality_editor.DEFAULT_MODEL)
    monkeypatch.setattr(service, "QUALITY_FALLBACK_MODEL", quality_editor.DEFAULT_FALLBACK_MODEL)
    monkeypatch.setattr(quality_editor, "_REVIEW_RETRY_DELAY", 0)
    called = []

    def video_review(url, *, json, headers, timeout, **kwargs):
        assert headers == {"x-goog-api-key": "test-key"}
        assert timeout == (10, 15)
        called.append(url.rsplit("/", 1)[-1].removesuffix(":generateContent"))
        part = json["contents"][0]["parts"][0]
        assert part["inlineData"]["mimeType"] == "video/mp4"
        sample = tmp_path / "probe.mp4"
        sample.write_bytes(base64.b64decode(part["inlineData"]["data"], validate=True))
        assert 6 <= quality_editor.ffprobe_duration(sample) <= 6.1
        if len(called) == 1:
            return SimpleNamespace(status_code=503)
        return SimpleNamespace(status_code=200, json=lambda: {
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": '{"color":"blue"}'}]}}],
        })

    monkeypatch.setattr(service.requests, "post", video_review)
    result = dashboard.post("/api/quality/check-video")
    assert result.status_code == 200, result.text
    assert result.json() == {"ok": True, "model": quality_editor.DEFAULT_FALLBACK_MODEL}
    assert called == [quality_editor.DEFAULT_MODEL, quality_editor.DEFAULT_FALLBACK_MODEL]
