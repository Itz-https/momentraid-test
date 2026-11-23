"""Watchlist-first activity timeline: migration, timestamps, clip publication and safety."""
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

import pytest
import app as service


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "activity.sqlite3")
    monkeypatch.setattr(service, "stop_event", threading.Event())
    monkeypatch.setattr(service, "checking_channels", set())
    monkeypatch.setattr(service, "cancel_events", {})
    monkeypatch.setattr(service, "recorder_processes", {})
    service.setup_db()
    return tmp_path


def add_channel_and_job(channel_id="watch-one", job_id="stream-one", status="recording"):
    with service.connect() as db:
        db.execute("""INSERT INTO channels(id,platform,handle,rights,active)
                      VALUES(?,'twitch','approved_creator',1,1)""", (channel_id,))
        db.execute("""INSERT INTO jobs(id,channel_id,creator,platform,title,status,started)
                      VALUES(?,?,'approved_creator','twitch','Approved live',?,?)""",
                   (job_id, channel_id, status, service.utcnow()))
    return channel_id, job_id


def test_activity_events_have_utc_timestamps_and_are_visible_in_overview(isolated):
    channel_id, job_id = add_channel_and_job()
    service.record_activity(channel_id, None, "checking", "Checking for a broadcast")
    service.record_job_activity(job_id, "recording", "Video is arriving")
    overview = service.overview()
    events = overview["activity_events"]
    assert [entry["stage"] for entry in events[:2]] == ["recording", "checking"]
    assert all(entry["channel_id"] == channel_id for entry in events)
    assert events[0]["job_id"] == job_id
    assert events[0]["created"].endswith("+00:00")
    assert datetime.fromisoformat(events[0]["created"]).tzinfo is not None


def test_saved_clip_creates_event_but_stopped_job_cannot_publish(isolated):
    channel_id, job_id = add_channel_and_job()
    assert service.save_clip_if_running(job_id, {
        "path": str(isolated / "clip.mp4"), "start": 134.5, "length": 12.0,
        "score": .8, "title": "Test highlight",
    })
    overview = service.overview()
    assert any(entry["stage"] == "clip_saved" and entry["job_id"] == job_id
               for entry in overview["activity_events"])
    assert any(clip["job_id"] == job_id for clip in overview["clips"])
    service.request_job_stop(job_id)
    service.modify("UPDATE jobs SET status='stopping' WHERE id=?", (job_id,))
    assert not service.save_clip_if_running(job_id, {
        "path": str(isolated / "second.mp4"), "start": 300, "length": 8, "score": .7,
    })
    assert len(service.select("SELECT id FROM clips WHERE job_id=?", (job_id,))) == 1


def test_offline_provider_check_is_logged_without_any_recording(isolated, monkeypatch):
    channel_id, _ = add_channel_and_job()
    channel = service.select("SELECT * FROM channels WHERE id=?", (channel_id,))[0]
    monkeypatch.setattr(service, "check_channel", lambda entry: None)
    service.perform_channel_check(channel)
    stages = [event["stage"] for event in service.overview()["activity_events"]]
    assert stages[:2] == ["offline", "checking"]
    assert service.select("SELECT COUNT(*) AS n FROM jobs")[0]["n"] == 1


def test_log_does_not_expose_provider_url_or_secret(isolated, monkeypatch):
    channel_id, _ = add_channel_and_job()
    monkeypatch.setattr(service, "YT_KEY", "SECRET_SAMPLE_VALUE")
    service.record_activity(channel_id, None, "failed",
                            "Provider URL https://example.test/video?token=123 key SECRET_SAMPLE_VALUE")
    data = service.overview()["activity_events"][0]["message"]
    assert "SECRET_SAMPLE_VALUE" not in data
    assert "https://" not in data
    assert "[video URL]" in data


def test_activity_table_migrates_without_deleting_existing_clips(isolated):
    channel_id, job_id = add_channel_and_job()
    service.modify("""INSERT INTO clips(id,job_id,path,created)
                      VALUES('old-clip',?,?,'NOW')""",
                   (job_id, str(isolated / "previous.mp4")))
    service.setup_db()
    assert service.select("SELECT id FROM clips WHERE id='old-clip'")
    assert service.select("SELECT name FROM sqlite_master WHERE name='activity_events'")


def test_activity_logging_failures_do_not_stop_streaming(monkeypatch):
    def blocked():
        raise sqlite3.OperationalError("busy")
    monkeypatch.setattr(service, "connect", blocked)
    service.record_activity("creator", "job", "recording", "still live")
    service.record_job_activity("job", "recording", "still live")


def test_dashboard_is_watchlist_first_without_create_or_replay_buttons(isolated):
    html = service.INDEX.read_text(encoding="utf-8")
    assert 'data-nav="watch" aria-current="page"' in html
    assert 'data-nav="create"' not in html
    assert 'data-nav="activity"' not in html
    assert 'id="liveDemoButton"' not in html
    assert 'id="watchTimeline"' in html
    assert 'id="activity" aria-labelledby="activityTitle"' in html.split('id="watch" data-screen', 1)[1]
    assert 'id="create" aria-labelledby="createTitle" hidden' in html
    assert "const screen = requested?.matches('[data-screen]') ? requested : $('watch');" in html
