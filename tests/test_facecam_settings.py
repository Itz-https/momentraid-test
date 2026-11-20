"""Exercise manual facecam rectangles through MomentRaid's upload and live APIs."""
import io
import json
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

import app as service


CROP = [0.12, 0.08, 0.23, 0.35]
SOURCE = b"synthetic source" * 100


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
    # Initialize the database inside each test. Skip automatic platform polls.
    client = TestClient(service.app)
    yield client
    client.close()


def add_creator(client, monkeypatch, **crop_options):
    monkeypatch.setattr(service, "TWITCH_ID", "test-client")
    monkeypatch.setattr(service, "TWITCH_SECRET", "test-secret")
    result = client.post("/api/channels", data={
        "platform": "twitch", "creator": "camera_test", "rights": "true",
        "layout": "split", "facecam": "bottom-left", **crop_options,
    })
    assert result.status_code == 200, result.text
    return client.get("/api/overview").json()["channels"][0]


def submit_upload(client, form, *, chunked):
    if not chunked:
        return client.post("/api/upload", data=form,
                           files={"file": ("source.mp4", SOURCE, "video/mp4")})
    session = uuid.uuid4().hex
    chunk = client.post("/api/upload/chunk", data={"session": session, "index": "0", "total": "1"},
                        files={"chunk": ("0000.part", SOURCE, "application/octet-stream")})
    assert chunk.status_code == 200, chunk.text
    return client.post("/api/upload/complete", data={
        **form, "session": session, "total": "1", "filename": "source.mp4",
    })


def test_legacy_rows_keep_facecam_preset_without_custom_crop(workspace):
    with service.connect() as db:
        db.executescript("""
            CREATE TABLE channels (
                id TEXT PRIMARY KEY, platform TEXT NOT NULL, handle TEXT NOT NULL,
                channel_id TEXT DEFAULT '', active INTEGER DEFAULT 1, rights INTEGER NOT NULL,
                last_checked TEXT DEFAULT '', status TEXT DEFAULT 'waiting',
                error TEXT DEFAULT '', last_live_id TEXT DEFAULT '', next_check REAL DEFAULT 0,
                layout TEXT NOT NULL DEFAULT 'blur', facecam TEXT NOT NULL DEFAULT 'top-left',
                quality_ai INTEGER NOT NULL DEFAULT 0, UNIQUE(platform, handle));
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, channel_id TEXT, creator TEXT NOT NULL,
                platform TEXT NOT NULL, stream_id TEXT DEFAULT '', stream_url TEXT DEFAULT '',
                title TEXT DEFAULT '', status TEXT NOT NULL, started TEXT, ended TEXT,
                error TEXT DEFAULT '', recording TEXT DEFAULT '',
                layout TEXT NOT NULL DEFAULT 'blur', facecam TEXT NOT NULL DEFAULT 'top-left',
                quality_ai INTEGER NOT NULL DEFAULT 0);
            INSERT INTO channels(id, platform, handle, rights, layout, facecam)
            VALUES('old-creator','twitch','saved_creator',1,'split','bottom-right');
            INSERT INTO jobs(id, channel_id, creator, platform, title, status, layout, facecam)
            VALUES('old-job','old-creator','saved_creator','twitch','Saved broadcast','done','split','bottom-right');
        """)
    service.setup_db()
    overview = workspace.get("/api/overview").json()
    for row in (overview["channels"][0], overview["jobs"][0]):
        assert row["layout"] == "split"
        assert row["facecam"] == "bottom-right"
        assert row["facecam_crop"] is None


def test_channel_crop_preserved_until_explicit_reset_and_snapshotted_for_live_job(workspace, monkeypatch):
    service.setup_db()
    creator = add_creator(workspace, monkeypatch, facecam_crop=json.dumps(CROP))
    assert creator["facecam_crop"] == CROP
    settings_url = f"/api/channels/{creator['id']}/settings"

    new_crop = [0.35, 0.45, 0.2, 0.4]
    change = workspace.post(settings_url, data={"facecam_crop": json.dumps(new_crop)})
    assert change.status_code == 200, change.text
    preset = workspace.post(settings_url, data={"facecam": "top-right"})
    assert preset.status_code == 200, preset.text
    saved = workspace.get("/api/overview").json()["channels"][0]
    assert saved["facecam"] == "top-right"
    assert saved["facecam_crop"] == new_crop

    monkeypatch.setattr(service, "check_channel", lambda channel: {
        "id": "live-broadcast", "url": "https://www.twitch.tv/camera_test", "title": "Test broadcast",
    })
    started = threading.Event()
    monkeypatch.setattr(service, "record_job", lambda *args, **kwargs: started.set())
    service.run_channel_check(creator["id"])
    assert started.wait(5)

    clear = workspace.post(settings_url, files={"facecam_crop": (None, "")})
    assert clear.status_code == 200, clear.text
    overview = workspace.get("/api/overview").json()
    assert overview["channels"][0]["facecam_crop"] is None
    assert overview["channels"][0]["facecam"] == "top-right"
    assert overview["jobs"][0]["status"] == "recording"
    assert overview["jobs"][0]["facecam_crop"] == new_crop


def test_active_capture_uses_updated_crop_on_next_segment(workspace, monkeypatch):
    service.setup_db()
    creator = add_creator(workspace, monkeypatch, facecam_crop=json.dumps(CROP))
    broadcast = {"id": "live-broadcast", "url": "https://www.twitch.tv/camera_test", "title": "Live"}
    job_id = service.record_detected_stream(creator, broadcast)
    assert job_id
    capture_finished = threading.Event()

    class OpenCapture:
        returncode = 0

        def __init__(self):
            self.stdout = io.BytesIO()

        def poll(self):
            return self.returncode if capture_finished.is_set() else None

        def wait(self, timeout=None):
            if not capture_finished.wait(timeout):
                raise service.subprocess.TimeoutExpired("synthetic capture", timeout)
            return self.returncode

        def terminate(self):
            capture_finished.set()

    monkeypatch.setattr(service.subprocess, "Popen", lambda *args, **kwargs: OpenCapture())
    crops = []
    change_results = []
    updated = [0.42, 0.55, 0.3, 0.22]

    def observe_two_segments(folder, writer_done, on_segment, **kwargs):
        try:
            first = folder / "part_0000.mkv"
            first.write_bytes(SOURCE)
            on_segment(first, 0, 0)
            assert not writer_done.is_set()
            change_results.append(workspace.post(f"/api/channels/{creator['id']}/settings", data={
                "facecam_crop": json.dumps(updated),
            }))
            on_segment(folder / "part_0001.mkv", 1, 60)
        finally:
            capture_finished.set()

    def fake_render(source, index, offset, output_root, name, *, on_clip, facecam_crop, **settings):
        crops.append(list(facecam_crop))
        output_root.mkdir(exist_ok=True)
        clip = output_root / f"clip_{index}.mp4"
        clip.write_bytes(b"finished clip")
        on_clip({"path": str(clip), "start": offset, "length": 5, "score": 0.8})

    monkeypatch.setattr(service, "watch_closed_segments", observe_two_segments)
    monkeypatch.setattr(service, "render_live_segment", fake_render)
    service.record_job(job_id, broadcast["url"], creator["handle"])
    assert len(change_results) == 1
    assert change_results[0].status_code == 200, change_results[0].text
    assert crops == [CROP, updated]
    assert service.select("SELECT status FROM jobs WHERE id=?", (job_id,)) == [{"status": "done"}]


def test_facecam_preview_route_returns_uncached_jpeg(workspace, monkeypatch):
    jpeg = b"\xff\xd8\xffpreview\xff\xd9"

    def preview(connect, root, channel_id, frame):
        assert connect is service.connect
        assert root == service.CHUNKS
        if channel_id == "missing":
            raise service.PreviewError(404, "No preview is available")
        assert channel_id == "creator"
        assert frame == 2
        return jpeg

    monkeypatch.setattr(service, "channel_facecam_preview", preview)
    result = workspace.get("/api/channels/creator/facecam-preview?frame=2", follow_redirects=False)
    assert result.status_code == 200, result.text
    assert result.content == jpeg
    assert result.headers["Content-Type"] == "image/jpeg"
    assert result.headers["Cache-Control"] == "no-store"
    missing = workspace.get("/api/channels/missing/facecam-preview")
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"] == "No preview is available"


@pytest.mark.parametrize(("mode", "chunked", "processor"), [
    ("manual", False, "render_short"),
    ("auto", False, "make_highlights"),
    ("montage", True, "make_montage"),
])
def test_upload_crop_reaches_renderer(workspace, monkeypatch, mode, chunked, processor):
    service.setup_db()
    monkeypatch.setattr(service, "ffprobe_duration", lambda path: 40)
    render = {}

    def fake_renderer(*args, **options):
        render.update(options)
        return []

    monkeypatch.setattr(service, processor, fake_renderer)
    form = {"rights": "true", "layout": "split", "facecam": "top-left",
            "facecam_crop": json.dumps(CROP), "mode": mode}
    if mode == "manual":
        form.update(start="2", end="8")
    result = submit_upload(workspace, form, chunked=chunked)
    assert result.status_code == 200, result.text

    job_id = result.json()["job_id"]
    deadline = time.monotonic() + 5
    while True:
        job = next(item for item in workspace.get("/api/overview").json()["jobs"] if item["id"] == job_id)
        if job["status"] in {"done", "failed"} or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    assert job["status"] == "done", job.get("error")
    assert job["facecam_crop"] == CROP
    assert render["layout"] == "split"
    assert list(render["facecam_crop"]) == CROP


@pytest.mark.parametrize("bad_crop", [
    "[broken",
    "[false,0.1,0.2,0.3]",
    "[0.05,0.05,-0.3,0.4]",
    "[0.9,0.8,0.2,0.4]",
    "[0.05,NaN,0.2,0.3]",
])
def test_invalid_facecam_crop_rejected_without_saving(workspace, monkeypatch, bad_crop):
    service.setup_db()
    creator = add_creator(workspace, monkeypatch, facecam_crop=json.dumps(CROP))
    settings = workspace.post(f"/api/channels/{creator['id']}/settings", data={"facecam_crop": bad_crop})
    assert settings.status_code == 400, settings.text
    for chunked in (False, True):
        response = submit_upload(workspace, {"rights": "true", "layout": "split", "facecam_crop": bad_crop},
                                 chunked=chunked)
        assert response.status_code == 400, response.text
    overview = workspace.get("/api/overview").json()
    assert overview["channels"][0]["facecam_crop"] == CROP
    assert overview["jobs"] == []
    assert list(service.UPLOADS.iterdir()) == []
