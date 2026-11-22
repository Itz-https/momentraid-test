"""Safety controls: stopping an active stream, pausing a creator and cancelling a queued render."""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
import app as service


@pytest.fixture
def client(tmp_path, monkeypatch):
    # Never read or change the developer's real Codespaces video/job database.
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "momentraid-test.sqlite3")
    with service.control_lock:
        service.cancel_events.clear()
        service.recorder_processes.clear()
    with TestClient(service.app) as test_client:
        yield test_client


def new_channel_job(channel="creator_one", *, status="recording"):
    cid = uuid.uuid4().hex[:16]
    jid = uuid.uuid4().hex[:16]
    with service.connect() as db:
        db.execute("INSERT INTO channels (id,platform,handle,rights,active) VALUES (?, 'youtube', ?, 1, 1)",
                   (cid, channel))
        db.execute("""INSERT INTO jobs (id,channel_id,creator,platform,title,status,started)
                      VALUES (?,?,?,'youtube','Test live',?,'NOW')""",
                   (jid, cid, channel, status))
    return cid, jid


class FakeRecorderProcess:
    def __init__(self):
        self.terminated = False
    def poll(self):
        return None if not self.terminated else -15
    def terminate(self):
        self.terminated = True


def test_pause_stops_current_recorder_and_prevents_monitoring(client):
    cid, jid = new_channel_job()
    process = FakeRecorderProcess()
    service.register_recorder_process(jid, process)
    response = client.post(f"/api/channels/{cid}/toggle")
    assert response.status_code == 200, response.text
    assert response.json()["active"] is False
    assert process.terminated
    assert service.cancelled(jid)
    assert service.select("SELECT status FROM jobs WHERE id=?", (jid,))[0]["status"] == "stopping"
    assert service.select("SELECT active FROM channels WHERE id=?", (cid,))[0]["active"] == 0


def test_remove_creator_stops_current_recorder_without_erasing_old_clips(client):
    cid, jid = new_channel_job("creator_two")
    service.modify("""INSERT INTO clips(id,job_id,path,start,duration,score,created)
                      VALUES(?,?,?,0,5,1,'NOW')""",
                   (uuid.uuid4().hex[:16], jid, "/tmp/previously-finished.mp4"))
    process = FakeRecorderProcess()
    service.register_recorder_process(jid, process)
    response = client.delete(f"/api/channels/{cid}")
    assert response.status_code == 200, response.text
    assert service.select("SELECT id FROM channels WHERE id=?", (cid,)) == []
    assert process.terminated
    assert service.select("SELECT id FROM clips WHERE job_id=?", (jid,))


def test_creator_actions_are_idempotent_and_leave_other_captures_running(client):
    first, first_job = new_channel_job("first_creator")
    second, second_job = new_channel_job("second_creator")
    first_recorder, second_recorder = FakeRecorderProcess(), FakeRecorderProcess()
    service.register_recorder_process(first_job, first_recorder)
    service.register_recorder_process(second_job, second_recorder)

    def update(creator, action):
        return client.post("/api/channels/actions", json={"channel_id": creator, "action": action})

    for _ in range(2):
        result = update(first, "pause")
        assert result.status_code == 200, result.text
        assert not result.json()["active"]
    assert first_recorder.terminated
    assert update(first, "remove").json() == {"ok": True, "removed": True}
    assert update(first, "remove").json() == {"ok": True, "removed": False}
    missing = update(first, "pause")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Creator is no longer in the Watchlist."
    assert not second_recorder.terminated
    assert service.select("SELECT id,active FROM channels") == [{"id": second, "active": 1}]
    assert service.select("SELECT status FROM jobs WHERE id=?", (second_job,)) == [{"status": "recording"}]


def test_stop_job_pauses_channel_and_stops_recorder(client):
    cid, jid = new_channel_job("creator_three")
    process = FakeRecorderProcess()
    service.register_recorder_process(jid, process)
    r = client.post(f"/api/jobs/{jid}/stop")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "stopping"
    assert process.terminated
    assert service.select("SELECT active FROM channels WHERE id=?", (cid,))[0]["active"] == 0


def test_cancelled_upload_does_not_begin_processing_or_publish_clip(client, monkeypatch):
    jid = uuid.uuid4().hex[:16]
    service.modify("""INSERT INTO jobs(id,creator,platform,title,status,started)
                      VALUES(?, 'Sample', 'upload', 'sample.mp4', 'queued', 'NOW')""", (jid,))
    r = client.post(f"/api/jobs/{jid}/stop")
    assert r.status_code == 200, r.text
    def fail_if_called(*args, **kwargs):
        raise AssertionError("Cancelled queued upload must not render")
    monkeypatch.setattr(service, "render_short", fail_if_called)
    service.safe_process_manual_job(jid, service.UPLOADS / "mock.mp4", "Sample", 1, 6)
    assert service.select("SELECT status FROM jobs WHERE id=?", (jid,))[0]["status"] == "cancelled"
    assert not service.select("SELECT id FROM clips WHERE job_id=?", (jid,))


def test_finished_job_cannot_be_stopped(client):
    jid = uuid.uuid4().hex[:16]
    service.modify("""INSERT INTO jobs(id,creator,platform,title,status,started)
                      VALUES(?, 'Sample', 'upload', 'sample.mp4', 'done', 'NOW')""", (jid,))
    r = client.post(f"/api/jobs/{jid}/stop")
    assert r.status_code == 409
