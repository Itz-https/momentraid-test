"""Channel parsing and platform authentication without network calls."""
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

import app as service


@pytest.mark.parametrize(("platform", "creator", "expected"), [
    ("youtube", "youtube.com/@SomeCreator/live", "@SomeCreator"),
    ("youtube", "HTTPS://WWW.YOUTUBE.COM/@SomeCreator", "@SomeCreator"),
    ("youtube", "https://www.youtube.com/@%E7%8C%AB%E3%81%AE%E5%AE%B6", "@猫の家"),
    ("youtube", "https://youtu.be/abcdefghijk?t=3", "https://www.youtube.com/watch?v=abcdefghijk"),
    ("youtube", "https://youtube.com/live/abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk"),
    ("twitch", "twitch.tv/SomeCreator", "somecreator"),
    ("twitch", "HTTPS://TWITCH.TV/SomeCreator", "somecreator"),
])
def test_parse_supported_creator_links(platform, creator, expected):
    assert service.parse_creator(platform, creator) == expected


@pytest.mark.parametrize(("platform", "creator"), [
    ("youtube", "https://youtube.com.invalid/@somecreator"),
    ("youtube", "https://youtube.com/watch?v=not-an-id"),
    ("twitch", "https://www.twitch.tv/videos/123456789"),
    ("twitch", "https://twitch.tv.attacker.invalid/somecreator"),
])
def test_parse_rejects_other_platform_paths(platform, creator):
    with pytest.raises(ValueError):
        service.parse_creator(platform, creator)


def test_add_youtube_video_watches_its_creator(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "channels.sqlite3")
    monkeypatch.setattr(service, "YT_KEY", "test-key")
    service.setup_db()
    channel_id = "UC" + "x" * 22

    def mock_get(url, *, params, headers=None):
        assert url == "https://www.googleapis.com/youtube/v3/videos"
        assert params["part"] == "snippet"
        assert params["id"] == "abcdefghijk"
        return {"items": [{"snippet": {"channelId": channel_id}}]}

    monkeypatch.setattr(service, "json_get", mock_get)
    client = TestClient(service.app)
    result = client.post("/api/channels", data={
        "platform": "youtube", "creator": "https://youtu.be/abcdefghijk", "rights": "true",
    })
    assert result.status_code == 200, result.text
    saved = service.select("SELECT handle, rights FROM channels")
    assert saved == [{"handle": channel_id, "rights": 1}]


@pytest.mark.parametrize(("file_contents", "expected"), [
    ("TWITCH_CLIENT_ID=file-app\nTWITCH_CLIENT_SECRET=file-secret\n", ("file-app", "file-secret")),
    ("TWITCH_CLIENT_ID=\nTWITCH_CLIENT_SECRET=\n", ("terminal-app", "terminal-secret")),
    ("TWITCH_CLIENT_ID=other-app\nTWITCH_CLIENT_SECRET=\n", ("terminal-app", "terminal-secret")),
    (None, ("terminal-app", "terminal-secret")),
])
def test_twitch_credential_pair_selection(tmp_path, monkeypatch, file_contents, expected):
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    monkeypatch.setenv("TWITCH_CLIENT_ID", "terminal-app")
    monkeypatch.setenv("TWITCH_CLIENT_SECRET", "terminal-secret")
    env_file = tmp_path / ".env"
    if file_contents is not None:
        env_file.write_text(file_contents, encoding="utf-8")
    loaded = service.load_dotenv(env_file)
    assert service.twitch_credentials(env_file if loaded else None) == expected


def test_twitch_retries_once_with_fresh_token(monkeypatch):
    monkeypatch.setattr(service, "TWITCH_ID", "test-app")
    monkeypatch.setattr(service, "TWITCH_SECRET", "test-secret")
    monkeypatch.setattr(service, "twitch_token", {"value": "expired-remotely", "expires": float("inf")})
    token_requests = []
    stream_tokens = []

    def token_response(url, *, data, timeout):
        assert url == "https://id.twitch.tv/oauth2/token"
        assert data["client_secret"] == "test-secret"
        token_requests.append(data["grant_type"])
        return SimpleNamespace(status_code=200, json=lambda: {"access_token": "fresh", "expires_in": 3600})

    def stream_response(url, *, params, headers, timeout):
        assert url == "https://api.twitch.tv/helix/streams"
        assert params == {"user_login": "somecreator"}
        stream_tokens.append(headers["Authorization"])
        if headers["Authorization"] == "Bearer expired-remotely":
            return SimpleNamespace(status_code=401, json=lambda: {"message": "Invalid OAuth token"})
        return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "1234", "title": "Test live"}]})

    monkeypatch.setattr(service.requests, "post", token_response)
    monkeypatch.setattr(service.requests, "get", stream_response)
    result = service.twitch_live({"handle": "somecreator"})
    assert result == {"id": "1234", "title": "Test live", "url": "https://www.twitch.tv/somecreator"}
    assert stream_tokens == ["Bearer expired-remotely", "Bearer fresh"]
    assert token_requests == ["client_credentials"]


def test_platform_connection_error_does_not_expose_credentials(monkeypatch):
    secret = "fake-credential-in-request-url"

    def network_error(*args, **kwargs):
        raise requests.ConnectionError(f"Request failed at https://example.invalid/?key={secret}")

    monkeypatch.setattr(service.requests, "get", network_error)
    with pytest.raises(RuntimeError) as error:
        service.json_get("https://www.googleapis.com/youtube/v3/search", params={"key": secret})
    assert secret not in str(error.value)
    assert "https://" not in str(error.value)


@pytest.mark.parametrize(("reasons", "help_text"), [
    ([], "key restrictions allow this server"),
    ([{"reason": "accessNotConfigured"}], "Enable YouTube Data API v3"),
    ([{"reason": "quotaExceeded"}], "quota was exceeded"),
])
def test_youtube_403_distinguishes_quota_access_and_configuration(monkeypatch, reasons, help_text):
    denied = SimpleNamespace(status_code=403, json=lambda: {"error": {"errors": reasons}})
    monkeypatch.setattr(service.requests, "get", lambda *args, **kwargs: denied)
    with pytest.raises(service.PlatformAPIError, match=help_text) as denial:
        service.youtube_streams("test-channel")
    assert denial.value.status == 403


@pytest.mark.parametrize(("denied_method", "prefix"), [
    ("post", "Twitch authentication returned HTTP 403."),
    ("get", "Twitch live lookup returned HTTP 403."),
])
def test_twitch_403_identifies_step_without_exposing_response(monkeypatch, denied_method, prefix):
    monkeypatch.setattr(service, "TWITCH_ID", "test-app")
    monkeypatch.setattr(service, "TWITCH_SECRET", "test-secret")
    monkeypatch.setattr(service, "twitch_token", {"value": "", "expires": 0})
    token = SimpleNamespace(status_code=200, json=lambda: {"access_token": "test-token", "expires_in": 60})
    denied = SimpleNamespace(status_code=403, json=lambda: {"message": "private response test-secret"})
    monkeypatch.setattr(service.requests, "post", lambda *args, **kwargs: token)
    monkeypatch.setattr(service.requests, denied_method, lambda *args, **kwargs: denied)
    with pytest.raises(service.PlatformAPIError) as denial:
        service.twitch_live({"handle": "somecreator"})
    assert str(denial.value).startswith(prefix)
    assert "test-secret" not in str(denial.value)
