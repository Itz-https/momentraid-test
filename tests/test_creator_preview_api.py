"""Public creator previews do not start monitoring or recording."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as service


TWITCH_THUMBNAIL = "https://static-cdn.jtvnw.net/previews-ttv/live_user_somecreator-{width}x{height}.jpg"
YOUTUBE_THUMBNAIL = "https://i.ytimg.com/vi/abcdefghijk/mqdefault_live.jpg"
JPEG = b"\xff\xd8\xffmock-thumbnail\xff\xd9"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "creator-preview.sqlite3")
    monkeypatch.setattr(service, "TWITCH_ID", "test-client")
    monkeypatch.setattr(service, "TWITCH_SECRET", "test-secret")
    monkeypatch.setattr(service, "YT_KEY", "test-youtube")

    def unexpected_capture(*args, **kwargs):
        raise AssertionError("A creator preview must never start a recorder")

    monkeypatch.setattr(service, "record_job", unexpected_capture)
    if hasattr(service, "creator_preview_cache"):
        service.creator_preview_cache.clear()
    service.setup_db()
    # Skip the automatic watcher. This suite only sends preview requests.
    workspace = TestClient(service.app)
    yield workspace
    workspace.close()


def test_typing_twitch_handle_or_url_previews_without_monitoring(client, monkeypatch):
    service.modify("""INSERT INTO channels(id,platform,handle,rights,quality_ai)
                      VALUES('existing','twitch','existing_creator',1,1)""")
    watchlist = service.select("SELECT * FROM channels")
    calls = []
    clock = 100.0

    def stream(handle):
        calls.append(("helix", handle))
        return {"id": "broadcast-1", "user_login": handle, "title": "Live",
                "thumbnail_url": TWITCH_THUMBNAIL}

    def thumbnail(platform, url):
        calls.append((platform, url))
        return JPEG

    monkeypatch.setattr(service, "twitch_stream", stream)
    monkeypatch.setattr(service, "fetch_live_thumbnail", thumbnail)
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock))

    response = client.get("/api/creator-preview", params={
        "platform": "twitch", "creator": " https://www.twitch.tv/SomeCreator ", "refresh": "0",
    }, follow_redirects=False)
    assert response.status_code == 200, response.text
    assert response.content == JPEG
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.headers["Cache-Control"] == "no-store"
    upstream = [("helix", "somecreator"), ("twitch", TWITCH_THUMBNAIL)]
    assert calls == upstream

    cached = client.get("/api/creator-preview", params={"platform": "twitch", "creator": "@SomeCreator"})
    assert cached.status_code == 200, cached.text
    assert cached.content == JPEG
    assert calls == upstream

    clock += 4
    refreshed = client.get("/api/creator-preview", params={
        "platform": "twitch", "creator": "somecreator", "refresh": "1",
    })
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.content == JPEG
    assert calls == upstream * 2
    assert service.select("SELECT * FROM channels") == watchlist
    assert service.select("SELECT id FROM jobs") == []
    assert service.select("SELECT id FROM clips") == []


def test_offline_creator_has_no_live_thumbnail(client, monkeypatch):
    calls = []

    def offline(handle):
        calls.append(handle)
        return None

    def unexpected_thumbnail(*args, **kwargs):
        pytest.fail("No thumbnail should be requested when the creator is offline")

    monkeypatch.setattr(service, "twitch_stream", offline)
    monkeypatch.setattr(service, "fetch_live_thumbnail", unexpected_thumbnail)
    response = client.get("/api/creator-preview", params={"platform": "twitch", "creator": "offline_creator"})
    assert response.status_code == 404, response.text
    assert "live" in response.json()["detail"].lower()
    assert calls == ["offline_creator"]
    assert service.select("SELECT id FROM channels") == []
    assert service.select("SELECT id FROM jobs") == []


def test_preview_reports_missing_credentials_before_contacting_twitch(client, monkeypatch):
    monkeypatch.setattr(service, "TWITCH_SECRET", "")

    def unexpected_stream(*args, **kwargs):
        pytest.fail("A request with missing Twitch credentials reached the provider")

    monkeypatch.setattr(service, "twitch_stream", unexpected_stream)
    response = client.get("/api/creator-preview", params={"platform": "twitch", "creator": "somecreator"})
    assert response.status_code == 400, response.text
    detail = response.json()["detail"].lower().replace("_", " ")
    assert "twitch client id" in detail and "secret" in detail and ".env" in detail


def test_preview_rejects_vod_links_as_twitch_creators(client, monkeypatch):
    def unexpected_stream(*args, **kwargs):
        pytest.fail("A Twitch VOD was sent to the live creator endpoint")

    monkeypatch.setattr(service, "twitch_stream", unexpected_stream)
    response = client.get("/api/creator-preview", params={
        "platform": "twitch", "creator": "https://www.twitch.tv/videos/123456",
    })
    assert response.status_code == 400, response.text


@pytest.mark.parametrize("ended", [False, True], ids=["live", "ended"])
def test_youtube_link_requires_official_live_response_before_thumbnail(client, monkeypatch, ended):
    calls = []

    def videos(url, *, params, headers=None):
        assert url == "https://www.googleapis.com/youtube/v3/videos"
        assert params["id"] == "abcdefghijk"
        assert params["part"] == "snippet,liveStreamingDetails"
        calls.append("videos")
        details = {"actualStartTime": "2026-11-20T06:00:00Z"}
        if ended:
            details["actualEndTime"] = "2026-11-20T07:00:00Z"
        return {"items": [{
            "id": "abcdefghijk",
            "snippet": {"liveBroadcastContent": "live",
                        "thumbnails": {"medium": {"url": YOUTUBE_THUMBNAIL}}},
            "liveStreamingDetails": details,
        }]}

    def thumbnail(platform, url):
        calls.append((platform, url))
        return JPEG

    monkeypatch.setattr(service, "json_get", videos)
    monkeypatch.setattr(service, "fetch_live_thumbnail", thumbnail)
    response = client.get("/api/creator-preview", params={
        "platform": "youtube", "creator": "https://www.youtube.com/live/abcdefghijk",
    })
    if ended:
        assert response.status_code == 404, response.text
        assert calls == ["videos"]
    else:
        assert response.status_code == 200, response.text
        assert response.content == JPEG
        assert calls == ["videos", ("youtube", YOUTUBE_THUMBNAIL)]
    assert service.select("SELECT id FROM channels") == []
    assert service.select("SELECT id FROM jobs") == []
