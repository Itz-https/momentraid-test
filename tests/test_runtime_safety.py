"""Exercise storage, recovery, and request protections through the app."""
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as service


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DATA", tmp_path)
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "runtime.sqlite3")
    monkeypatch.setattr(service, "stop_event", threading.Event())
    for name in ("CLIPS", "UPLOADS", "CHUNKS"):
        folder = tmp_path / name.lower()
        folder.mkdir()
        monkeypatch.setattr(service, name, folder)
    monkeypatch.setattr(service, "TWITCH_ID", "test-client")
    monkeypatch.setattr(service, "TWITCH_SECRET", "test-secret")
    monkeypatch.delenv("MOMENTRAID_PUBLIC_ORIGIN", raising=False)
    monkeypatch.delenv("CODESPACE_NAME", raising=False)
    monkeypatch.delenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", raising=False)
    service.setup_db()
    connection = TestClient(service.app, base_url="http://127.0.0.1:8000")
    yield connection
    connection.close()


def test_channel_writes_require_the_browser_origin(workspace, monkeypatch):
    monkeypatch.setattr(service, "check_channel", lambda channel: None)
    creator = {"platform": "twitch", "creator": "permitted_creator", "rights": "true"}

    for headers in ({"Origin": "https://other.example"}, {"Origin": "null"},
                    {"Origin": "https://127.0.0.1:8000"}, {"Sec-Fetch-Site": "cross-site"},
                    {"Sec-Fetch-Site": "same-site"}):
        response = workspace.post("/api/channels", data=creator, headers=headers)
        assert response.status_code == 403, response.text
    assert workspace.get("/api/overview").json()["channels"] == []
    same_origin = {"Origin": "http://127.0.0.1:8000", "Sec-Fetch-Site": "same-origin"}
    rejected = workspace.post("/api/channels", data={**creator, "rights": "false"}, headers=same_origin)
    assert rejected.status_code == 400
    assert workspace.post("/api/channels", data=creator, headers=same_origin).status_code == 200
    assert workspace.post("/api/channels", data=creator, headers=same_origin).status_code == 409

    monkeypatch.setenv("CODESPACE_NAME", "private-workspace")
    monkeypatch.setenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
    monkeypatch.setenv("PORT", "8000")
    gateway = {"Origin": "https://private-workspace-8000.app.github.dev", "Sec-Fetch-Site": "same-origin"}
    forwarded = workspace.post("/api/channels", data={**creator, "creator": "forwarded_creator"}, headers=gateway)
    assert forwarded.status_code == 200, forwarded.text
    wrong_port = {**gateway, "Origin": "https://private-workspace-8001.app.github.dev"}
    assert workspace.post("/api/channels", data=creator, headers=wrong_port).status_code == 403


def test_watchlist_controls_use_the_dashboard_token_through_a_forwarded_port(workspace, monkeypatch):
    # The forwarded URL and the internal Host differ, and the forwarding
    # environment variables may be missing.
    external = {"Origin": "https://private-workspace-8000.app.github.dev", "Sec-Fetch-Site": "same-origin"}
    creator = {"platform": "twitch", "creator": "forwarded_creator", "rights": "true"}
    page = workspace.get("/")
    assert page.headers["cache-control"] == "no-store"
    token = re.search(r'<meta name="momentraid-csrf" content="([\w-]+)">', page.text).group(1)
    assert token != "__MOMENTRAID_CSRF__"
    dashboard = {**external, "X-MomentRaid-CSRF": token}

    for headers in (external, {**external, "X-MomentRaid-CSRF": "stale"},
                    {**dashboard, "Origin": "https://other.example", "Sec-Fetch-Site": "cross-site"},
                    {**dashboard, "Origin": "https://other-workspace-8000.app.github.dev", "Sec-Fetch-Site": "same-site"}):
        assert workspace.post("/api/channels", data=creator, headers=headers).status_code == 403

    assert workspace.post("/api/channels", data=creator, headers=dashboard).status_code == 200
    channel_id = workspace.get("/api/overview").json()["channels"][0]["id"]
    checks = []
    monkeypatch.setattr(service, "run_channel_check", lambda channel, **options: checks.append(channel))
    assert workspace.post(f"/api/channels/{channel_id}/check", headers=dashboard).status_code == 200
    assert checks == [channel_id]

    for action, result in (("pause", {"active": False}), ("resume", {"active": True}), ("remove", {"removed": True})):
        # Browsers can send an opaque Origin under some referrer policies.
        response = workspace.post("/api/channels/actions", headers={**dashboard, "Origin": "null"},
                                  json={"channel_id": channel_id, "action": action})
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True, **result}
    assert workspace.get("/api/overview").json()["channels"] == []


def wait_until(check, timeout=12):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = check()
        if value:
            return value
        time.sleep(.04)
    pytest.fail("The background job did not finish.")


def test_uploads_queue_and_retention_requires_an_export(workspace, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    processed = []
    monkeypatch.setattr(service, "DELETE_SOURCE_AFTER_EXPORT", True)

    def make_clips(source, output, creator, *, on_clip, **_options):
        processed.append(creator)
        if creator == "first":
            entered.set()
            assert release.wait(6)
            output.mkdir(parents=True)
            destination = output / "example.mp4"
            destination.write_bytes(b"clip")
            on_clip({"path": str(destination), "start": 0, "length": 5, "score": 1})
        return []

    def upload(name):
        result = workspace.post("/api/upload", files={"file": (name + ".mp4", b"recording" * 200, "video/mp4")},
                                data={"rights": "true"})
        assert result.status_code == 200, result.text
        return result.json()["job_id"]

    monkeypatch.setattr(service, "make_highlights", make_clips)
    first = upload("first")
    try:
        assert entered.wait(3)
        second = upload("second")
        assert processed == ["first"]
        assert service.select("SELECT status FROM jobs WHERE id=?", (second,)) == [{"status": "queued"}]
    finally:
        release.set()
    wait_until(lambda: service.upload_worker is None)
    assert processed == ["first", "second"]
    assert not (service.UPLOADS / f"{first}.mp4").exists()
    assert (service.CLIPS / first / "example.mp4").is_file()
    assert (service.UPLOADS / f"{second}.mp4").is_file()


def test_low_disk_rejects_upload_before_saving(workspace, monkeypatch):
    usage = shutil.disk_usage(service.DATA)
    monkeypatch.setattr(service, "MIN_FREE_BYTES", usage.free + 1)
    result = workspace.post("/api/upload", files={"file": ("source.mp4", b"media" * 250, "video/mp4")},
                            data={"rights": "true"})
    assert result.status_code == 507, result.text
    assert list(service.UPLOADS.iterdir()) == []
    assert service.select("SELECT id FROM jobs") == []


def test_interrupted_source_merges_and_local_mode_recovers_a_clip(workspace):
    folder = service.CHUNKS / "interrupted-one"
    folder.mkdir()
    first = folder / "part_0000.mkv"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x72:r=12:d=4",
        "-threads:v", "2", "-c:v", "libx264", str(first),
    ], check=True, timeout=15)
    shutil.copyfile(first, folder / "part_0001.mkv")
    unreadable = folder / "part_0002.mkv"
    unreadable.write_bytes(b"incomplete data")
    service.modify("""INSERT INTO jobs(id,creator,platform,status)
                       VALUES('interrupted-one','creator','twitch','recording')""")
    with TestClient(service.app):
        wait_until(lambda: service.select("SELECT id FROM jobs WHERE source_recovered=1"))
    [job] = service.select("SELECT status,recording,source_recovered FROM jobs")
    assert job["status"] == "interrupted" and job["source_recovered"]
    assert Path(job["recording"]) == folder / "full_stream.mkv"
    assert service.ffprobe_duration(Path(job["recording"])) == pytest.approx(8, abs=.25)
    assert not first.is_file() and not (folder / "part_0001.mkv").is_file()
    assert unreadable.is_file()
    clips = service.select("SELECT path FROM clips WHERE job_id='interrupted-one'")
    assert clips and all(Path(item["path"]).is_file() for item in clips)
    with TestClient(service.app):
        # The next startup has no recovery work for the same source.
        assert service.select("SELECT id FROM jobs WHERE source_recovered=0") == []
    assert service.select("SELECT path FROM clips WHERE job_id='interrupted-one'") == clips


def test_download_number_is_stable_and_media_paths_remain_guarded(workspace):
    service.modify("INSERT INTO jobs(id,creator,platform,status) VALUES('job','Arcade Player','upload','done')")
    folder = service.CLIPS / "job"
    folder.mkdir()
    for index in (1, 2):
        source = folder / f"clip{index}.mp4"
        source.write_bytes(b"clip")
        assert service.save_clip_if_running("job", {"path": str(source), "start": 0, "length": 5, "score": 1})
    first, second = service.select("SELECT id,ordinal FROM clips ORDER BY rowid")
    assert workspace.delete(f"/api/clips/{first['id']}").status_code == 200
    url = f"/api/clips/{second['id']}"
    download = workspace.get(url + "/download")
    assert download.status_code == 200
    assert "Arcade_Player_job_02.mp4" in download.headers["content-disposition"]
    outside = service.DATA / "outside.mp4"
    outside.write_bytes(b"outside library")
    service.modify("UPDATE clips SET path=? WHERE id=?", (str(outside), second["id"]))
    assert workspace.get(url + "/video").status_code == 404
    assert workspace.get(url + "/download").status_code == 404


def test_shutdown_signals_owned_recorders(workspace):
    running = threading.Event()

    class Process:
        def poll(self):
            return None if running.is_set() else 0

        def terminate(self):
            running.clear()

    # Exercise a complete shutdown with a registered recorder.
    with TestClient(service.app):
        running.set()
        service.register_recorder_process("shutdown", Process())
    assert not running.is_set()
    with service.control_lock:
        service.recorder_processes.pop("shutdown", None)
