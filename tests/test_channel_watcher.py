"""Regression coverage for stale polls and retries while a broadcast stays live."""
import threading

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import app as service


LIVE = {
    "id": "broadcast-123",
    "url": "https://www.twitch.tv/creator",
    "title": "Testing live",
}


@pytest.fixture
def watcher(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "watcher.sqlite3")
    monkeypatch.setattr(service, "stop_event", threading.Event())
    monkeypatch.setattr(service, "checking_channels", set())
    monkeypatch.setattr(service, "notification", lambda message: None)
    service.setup_db()
    service.modify("INSERT INTO channels(id,platform,handle,rights) VALUES(?,?,?,?)",
                   ("creator", "twitch", "creator", 1))


def test_pause_and_resume_during_api_check_discards_stale_detection(watcher, monkeypatch):
    def pause_and_resume(_channel):
        assert not service.toggle_channel("creator")["active"]
        assert service.toggle_channel("creator")["active"]
        return LIVE

    monkeypatch.setattr(service, "check_channel", pause_and_resume)
    service.run_channel_check("creator")
    assert service.select("SELECT id FROM jobs") == []
    assert service.select("SELECT next_check FROM channels")[0]["next_check"] == 0


def test_manual_check_reserves_before_dispatch_and_throttles_repeats(watcher, monkeypatch):
    monkeypatch.setattr(service, "check_channel", lambda channel: None)
    first = service.claim_channel_check("creator", manual=True)
    with pytest.raises(HTTPException, match="already running") as in_progress:
        service.claim_channel_check("creator", manual=True)
    assert in_progress.value.status_code == 429
    assert service.claim_channel_check("creator", manual=False) is None
    service.perform_channel_check(first)
    with pytest.raises(HTTPException, match="seconds") as rate_limited:
        service.claim_channel_check("creator", manual=True)
    assert int(rate_limited.value.headers["Retry-After"]) > 0
    assert service.select("SELECT status FROM channels")[0]["status"] == "offline"


def test_aliases_share_one_recording_and_at_most_one_retry(watcher, monkeypatch):
    monkeypatch.setattr(service, "check_channel", lambda channel: LIVE)
    service.modify("INSERT INTO channels(id,platform,handle,rights) VALUES(?,?,?,?)",
                   ("alias", "twitch", "alias", 1))
    attempts = []

    class FakeThread:
        def __init__(self, *, target, args, daemon, name):
            assert target is service.record_job
            self.args = args

        def start(self):
            attempts.append(self.args)

    monkeypatch.setattr(service.threading, "Thread", FakeThread)
    service.run_channel_check("creator")
    service.run_channel_check("alias")
    assert len(attempts) == 1
    assert attempts[0][1:] == (LIVE["url"], "creator")

    for failure in ("failed", "interrupted"):
        service.modify("UPDATE jobs SET status=? WHERE id=?", (failure, attempts[-1][0]))
        service.modify("UPDATE channels SET next_check=0")
        service.run_channel_check("creator")
        service.run_channel_check("alias")

    assert len(attempts) == 2
    assert attempts[1][1:] == (LIVE["url"], "creator")


def test_adding_a_creator_wakes_watcher_during_another_live_check(watcher, monkeypatch):
    first_check_started = threading.Event()
    release_first_check = threading.Event()
    second_capture_started = threading.Event()
    monkeypatch.setattr(service, "TWITCH_ID", "client")
    monkeypatch.setattr(service, "TWITCH_SECRET", "secret")

    def check(channel):
        if channel["handle"] == "creator":
            first_check_started.set()
            if not release_first_check.wait(5):
                raise TimeoutError("First test check was not released")
            return None
        return {**LIVE, "id": "second-stream", "url": "https://www.twitch.tv/second"}

    def record(job_id, url, creator):
        if creator == "second":
            second_capture_started.set()

    monkeypatch.setattr(service, "check_channel", check)
    monkeypatch.setattr(service, "record_job", record)
    with TestClient(service.app) as client:
        try:
            assert first_check_started.wait(3)
            added = client.post("/api/channels", data={"creator": "second", "platform": "twitch", "rights": "true"})
            assert added.status_code == 200, added.text
            assert second_capture_started.wait(3), "Second creator was blocked by the first lookup"
            [job] = service.select("SELECT creator,status FROM jobs")
            assert job == {"creator": "second", "status": "recording"}
        finally:
            release_first_check.set()
