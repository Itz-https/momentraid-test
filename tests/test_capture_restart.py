"""Verify explicit restart rules for Twitch broadcasts already in job history."""
import threading
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as service


LIVE = {
    "id": "still-live-broadcast",
    "url": "https://www.twitch.tv/restart_creator",
    "title": "Still-live broadcast",
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "restart.sqlite3")
    monkeypatch.setattr(service, "CHUNKS", tmp_path / "captures")
    monkeypatch.setattr(service, "CLIPS", tmp_path / "clips")
    monkeypatch.setattr(service, "UPLOADS", tmp_path / "uploads")
    monkeypatch.setattr(service, "stop_event", threading.Event())
    monkeypatch.setattr(service, "checking_channels", set())
    monkeypatch.setattr(service, "cancel_events", {})
    monkeypatch.setattr(service, "recorder_processes", {})
    monkeypatch.setattr(service, "capture_threads", {})
    monkeypatch.setattr(service, "TWITCH_ID", "test-client")
    monkeypatch.setattr(service, "TWITCH_SECRET", "test-secret")
    monkeypatch.setattr(service, "notification", lambda message: None)
    monkeypatch.setattr(service, "check_channel", lambda channel: LIVE)
    monkeypatch.setattr(service, "record_job", lambda *args: None)
    service.setup_db()
    workspace = TestClient(service.app)  # Automatic polls are triggered explicitly in each test.
    yield workspace
    workspace.close()


def channels(client):
    return client.get("/api/overview").json()["channels"]


def creator(client, channel_id):
    return next(channel for channel in channels(client) if channel["id"] == channel_id)


def add_creator(client, handle="restart_creator"):
    result = client.post("/api/channels", data={"platform": "twitch", "creator": handle, "rights": "true"})
    assert result.status_code == 200, result.text
    return next(channel["id"] for channel in channels(client) if channel["handle"] == handle)


def all_jobs():
    return service.select("SELECT * FROM jobs ORDER BY rowid")


def set_due(channel_id):
    service.modify("UPDATE channels SET next_check=0 WHERE id=?", (channel_id,))


def finished_checks(*channel_ids):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        with service.check_lock:
            if service.checking_channels.isdisjoint(channel_ids):
                return
        time.sleep(0.025)
    pytest.fail("Creator checks did not finish")


def request_restart(client, channel_id):
    return client.post(f"/api/channels/{channel_id}/check", data={"restart": "true"})


def seed_previous_job(channel_id, status, *, clip=False):
    job_id = uuid.uuid4().hex[:16]
    service.modify("""INSERT INTO jobs(id,channel_id,creator,platform,stream_id,stream_url,title,status,
                                       started,ended,clips_published)
                      VALUES(?,?,'restart_creator','twitch',?,?,?,?, '2026-11-20 06:00:00 UTC',
                             '2026-11-20 06:01:00 UTC',?)""",
                   (job_id, channel_id, LIVE["id"], LIVE["url"], LIVE["title"], status, int(clip)))
    if clip:
        service.modify("""INSERT INTO clips(id,job_id,path,start,duration,score,created)
                          VALUES(?,?,?,0,5,1,'2026-11-20 06:00:05 UTC')""",
                       (uuid.uuid4().hex[:16], job_id, str(service.CLIPS / job_id / "saved.mp4")))
    return job_id


def test_stop_requires_resuming_then_explicit_restart_even_with_clips(client):
    channel_id = add_creator(client)
    service.run_channel_check(channel_id)
    [first] = all_jobs()
    assert first["status"] == "recording"
    clip_path = service.CLIPS / first["id"] / "saved.mp4"
    assert service.save_clip_if_running(first["id"], {"path": str(clip_path), "start": 15, "length": 5, "score": 1})

    stop = client.post(f"/api/jobs/{first['id']}/stop")
    assert stop.status_code == 200, stop.text
    assert all_jobs()[0]["status"] == "stopping"
    service.setup_db()  # A server restart must not turn a deliberate stop into an automatic retry.
    assert all_jobs()[0]["status"] == "cancelled"
    assert not creator(client, channel_id)["can_restart_capture"]
    paused = request_restart(client, channel_id)
    assert paused.status_code == 409, paused.text
    assert len(all_jobs()) == 1

    resumed = client.post(f"/api/channels/{channel_id}/toggle")
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["active"]
    service.run_channel_check(channel_id)
    assert len(all_jobs()) == 1
    current = creator(client, channel_id)
    assert current["can_restart_capture"]
    assert current["capture_block_reason"] == "stopped"
    assert current["capture_job_id"] == first["id"]

    set_due(channel_id)
    ordinary = client.post(f"/api/channels/{channel_id}/check")
    assert ordinary.status_code == 200, ordinary.text
    finished_checks(channel_id)
    assert len(all_jobs()) == 1

    set_due(channel_id)
    restart = request_restart(client, channel_id)
    assert restart.status_code == 200, restart.text
    finished_checks(channel_id)
    old, current_job = all_jobs()
    assert old["id"] == first["id"] and old["status"] == "cancelled"
    assert current_job["id"] != first["id"]
    assert current_job["stream_id"] == first["stream_id"] == LIVE["id"]
    assert current_job["status"] == "recording"
    assert len(service.select("SELECT id FROM clips WHERE job_id=?", (first["id"],))) == 1
    current = creator(client, channel_id)
    assert not current["can_restart_capture"]
    assert current["capture_block_reason"] == "capture_active"
    assert current["capture_job_id"] == current_job["id"]


@pytest.mark.parametrize(("previous_status", "reason"), [
    ("cancelled", "stopped"),
    ("interrupted", "interrupted"),
    ("failed", "failed"),
])
def test_readded_creator_can_restart_previous_unsuccessful_capture(client, previous_status, reason):
    old_channel = add_creator(client)
    old_job = seed_previous_job(old_channel, previous_status, clip=True)
    removed = client.delete(f"/api/channels/{old_channel}")
    assert removed.status_code == 200, removed.text
    channel_id = add_creator(client)
    assert channel_id != old_channel
    service.run_channel_check(channel_id)
    assert [job["id"] for job in all_jobs()] == [old_job]
    current = creator(client, channel_id)
    assert current["can_restart_capture"]
    assert current["capture_block_reason"] == reason
    assert current["capture_job_id"] == old_job

    set_due(channel_id)
    restarted = request_restart(client, channel_id)
    assert restarted.status_code == 200, restarted.text
    finished_checks(channel_id)
    previous, current_job = all_jobs()
    assert previous["channel_id"] == old_channel
    assert current_job["channel_id"] == channel_id
    assert current_job["stream_id"] == previous["stream_id"] == LIVE["id"]
    assert current_job["status"] == "recording"
    assert len(service.select("SELECT id FROM clips WHERE job_id=?", (old_job,))) == 1


def test_completed_capture_blocks_same_broadcast_but_not_new_one(client, monkeypatch):
    channel_id = add_creator(client)
    original = seed_previous_job(channel_id, "done", clip=True)
    service.run_channel_check(channel_id)
    current = creator(client, channel_id)
    assert not current["can_restart_capture"]
    assert current["capture_block_reason"] == "already_finished"
    assert current["capture_job_id"] == original

    set_due(channel_id)
    attempt = request_restart(client, channel_id)
    assert attempt.status_code in {200, 409}, attempt.text
    finished_checks(channel_id)
    assert [job["id"] for job in all_jobs()] == [original]

    monkeypatch.setattr(service, "check_channel", lambda channel: {**LIVE, "id": "next-broadcast"})
    set_due(channel_id)
    service.run_channel_check(channel_id)
    old, new = all_jobs()
    assert old["id"] == original
    assert new["stream_id"] == "next-broadcast" and new["status"] == "recording"


def test_concurrent_restarts_across_creator_aliases_launch_only_one_capture(client, monkeypatch):
    old_channel = add_creator(client)
    alias = add_creator(client, "restart_alias")
    old_job = seed_previous_job(old_channel, "cancelled", clip=True)
    for channel_id in (old_channel, alias):
        service.run_channel_check(channel_id)
        assert creator(client, channel_id)["can_restart_capture"]
        set_due(channel_id)

    checks_joined = threading.Barrier(2)
    launched = threading.Event()
    launches = []

    def matching_live(channel):
        checks_joined.wait(timeout=5)
        return LIVE

    def launch(job_id, stream_url, handle):
        launches.append(job_id)
        launched.set()

    monkeypatch.setattr(service, "check_channel", matching_live)
    monkeypatch.setattr(service, "record_job", launch)
    for channel_id in (old_channel, alias):
        attempt = request_restart(client, channel_id)
        assert attempt.status_code == 200, attempt.text
    finished_checks(old_channel, alias)
    assert launched.wait(5)
    original, active = all_jobs()
    assert original["id"] == old_job
    assert active["stream_id"] == LIVE["id"] and active["status"] == "recording"
    assert launches == [active["id"]]
    for channel_id in (old_channel, alias):
        current = creator(client, channel_id)
        assert not current["can_restart_capture"]
        assert current["capture_block_reason"] == "capture_active"
        assert current["capture_job_id"] == active["id"]


def test_terminal_job_cannot_restart_while_capture_worker_is_cleaning_up(client):
    channel_id = add_creator(client)
    original = seed_previous_job(channel_id, "cancelled", clip=True)
    release = threading.Event()
    previous_worker = threading.Thread(target=release.wait, daemon=True)
    previous_worker.start()
    with service.control_lock:
        service.capture_threads[original] = previous_worker
    try:
        service.run_channel_check(channel_id)
        current = creator(client, channel_id)
        assert not current["can_restart_capture"]
        assert current["capture_block_reason"] == "capture_active"
        assert current["capture_job_id"] == original

        set_due(channel_id)
        during_cleanup = request_restart(client, channel_id)
        assert during_cleanup.status_code in {200, 409}, during_cleanup.text
        finished_checks(channel_id)
        assert [job["id"] for job in all_jobs()] == [original]
    finally:
        release.set()
        previous_worker.join(timeout=5)
        with service.control_lock:
            service.capture_threads.pop(original, None)

    assert not previous_worker.is_alive()
    current = creator(client, channel_id)
    assert current["can_restart_capture"]
    assert current["capture_block_reason"] == "stopped"
    set_due(channel_id)
    after_cleanup = request_restart(client, channel_id)
    assert after_cleanup.status_code == 200, after_cleanup.text
    finished_checks(channel_id)
    assert [job["status"] for job in all_jobs()] == ["cancelled", "recording"]


def test_repeated_automatic_polls_coalesce_offline_and_stopped_activity(client, monkeypatch):
    channel_id = add_creator(client)
    monkeypatch.setattr(service, "check_channel", lambda channel: None)
    for _ in range(3):
        set_due(channel_id)
        service.run_channel_check(channel_id)

    original = seed_previous_job(channel_id, "cancelled")
    monkeypatch.setattr(service, "check_channel", lambda channel: LIVE)
    for _ in range(3):
        set_due(channel_id)
        service.run_channel_check(channel_id)

    overview = client.get("/api/overview").json()
    events = [event for event in overview["activity_events"] if event["channel_id"] == channel_id]
    stages = [event["stage"] for event in events]
    assert stages.count("checking") == 1
    assert stages.count("offline") == 1
    [blocked] = [event for event in events if event["stage"] == "capture_stopped"]
    assert blocked["job_id"] == original
    assert [job["id"] for job in all_jobs()] == [original]


def test_restart_bypasses_recent_poll_but_retains_its_own_cooldown(client, monkeypatch):
    channel_id = add_creator(client)
    seed_previous_job(channel_id, "cancelled", clip=True)
    elapsed = 0.0
    wall_start = time.time()
    monotonic_start = time.monotonic()
    monkeypatch.setattr(service, "time", SimpleNamespace(
        time=lambda: wall_start + elapsed,
        monotonic=lambda: monotonic_start + elapsed,
    ))
    provider_checks = []

    def live(channel):
        provider_checks.append(channel["id"])
        return LIVE

    monkeypatch.setattr(service, "check_channel", live)
    service.run_channel_check(channel_id)
    assert creator(client, channel_id)["can_restart_capture"]
    elapsed += 11

    # Reproduce the ordinary "try in 49 seconds" response following an auto poll.
    ordinary = client.post(f"/api/channels/{channel_id}/check")
    assert ordinary.status_code == 429, ordinary.text
    assert int(ordinary.headers["Retry-After"]) == 49
    assert provider_checks == [channel_id]

    restarted = request_restart(client, channel_id)
    assert restarted.status_code == 200, restarted.text
    finished_checks(channel_id)
    assert [job["status"] for job in all_jobs()] == ["cancelled", "recording"]
    assert provider_checks == [channel_id, channel_id]

    # After startup the interrupted replacement is eligible again, but the
    # separate restart deadline is still stored on the creator.
    service.setup_db()
    assert [job["status"] for job in all_jobs()] == ["cancelled", "interrupted"]
    assert creator(client, channel_id)["can_restart_capture"]
    retry = request_restart(client, channel_id)
    assert retry.status_code == 429, retry.text
    retry_after = int(retry.headers["Retry-After"])
    assert retry_after > 0
    assert provider_checks == [channel_id, channel_id]

    elapsed += retry_after + 1
    allowed_again = request_restart(client, channel_id)
    assert allowed_again.status_code == 200, allowed_again.text
    finished_checks(channel_id)
    assert [job["status"] for job in all_jobs()] == ["cancelled", "interrupted", "recording"]
    assert provider_checks == [channel_id, channel_id, channel_id]


def test_restart_during_in_flight_poll_waits_without_spending_restart_attempt(client, monkeypatch):
    channel_id = add_creator(client)
    seed_previous_job(channel_id, "cancelled")
    service.run_channel_check(channel_id)
    assert creator(client, channel_id)["can_restart_capture"]

    lookup_started = threading.Event()
    release_lookup = threading.Event()
    calls = []

    def live(channel):
        calls.append(channel["id"])
        lookup_started.set()
        if not release_lookup.wait(5):
            raise TimeoutError("The test did not release the provider lookup")
        return LIVE

    monkeypatch.setattr(service, "check_channel", live)
    set_due(channel_id)
    polling = threading.Thread(target=service.run_channel_check, args=(channel_id,), daemon=True)
    polling.start()
    try:
        assert lookup_started.wait(5)
        pending = request_restart(client, channel_id)
        assert pending.status_code == 429, pending.text
        assert calls == [channel_id]
    finally:
        release_lookup.set()
        polling.join(timeout=5)

    assert not polling.is_alive()
    assert len(all_jobs()) == 1
    # The just-finished poll has refreshed the ordinary deadline. A Restart
    # can reserve its first slot now that the in-flight lookup is gone.
    restarted = request_restart(client, channel_id)
    assert restarted.status_code == 200, restarted.text
    finished_checks(channel_id)
    assert [job["status"] for job in all_jobs()] == ["cancelled", "recording"]
    assert calls == [channel_id, channel_id]


def test_restart_permission_does_not_follow_provider_to_different_stopped_broadcast(client, monkeypatch):
    channel_id = add_creator(client)
    original = seed_previous_job(channel_id, "cancelled", clip=True)
    still_live = {**LIVE, "id": "different-stopped-broadcast"}
    other_job = seed_previous_job(channel_id, "cancelled", clip=True)
    service.modify("UPDATE jobs SET stream_id=? WHERE id=?", (still_live["id"], other_job))
    service.run_channel_check(channel_id)
    current = creator(client, channel_id)
    assert current["can_restart_capture"]
    assert current["capture_job_id"] == original

    monkeypatch.setattr(service, "check_channel", lambda channel: still_live)
    attempt = request_restart(client, channel_id)
    assert attempt.status_code == 200, attempt.text
    finished_checks(channel_id)
    assert [job["id"] for job in all_jobs()] == [original, other_job]
    current = creator(client, channel_id)
    assert current["capture_job_id"] == other_job
    assert current["capture_block_reason"] == "stopped"
