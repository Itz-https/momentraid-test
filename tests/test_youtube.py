import json
from pathlib import Path

import pytest

import youtube


class Reply:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}
    def json(self): return self._body


def test_login_waits_then_returns_the_refresh_token(monkeypatch):
    replies = iter([Reply(428, {"error": "authorization_pending"}), Reply(200, {"refresh_token": "r1"})])
    monkeypatch.setattr(youtube.requests, "post", lambda *a, **k: next(replies))
    assert youtube.check_login("id", "secret", "dev") == ""
    assert youtube.check_login("id", "secret", "dev") == "r1"


def test_login_failure_is_explained(monkeypatch):
    monkeypatch.setattr(youtube.requests, "post", lambda *a, **k: Reply(400, {"error": "access_denied"}))
    with pytest.raises(youtube.YouTubeError, match="access_denied"):
        youtube.check_login("id", "secret", "dev")


def test_upload_sends_metadata_then_the_file(monkeypatch, tmp_path):
    video = tmp_path / "c.mp4"
    video.write_bytes(b"x" * 10)
    sent = {}
    def post(url, **kwargs):
        sent["meta"], sent["headers"] = kwargs["json"], kwargs["headers"]
        return Reply(200, headers={"Location": "https://upload/session"})
    def put(url, data, **kwargs):
        sent["url"], sent["body"] = url, data.read()
        return Reply(200, {"id": "vid123"})
    monkeypatch.setattr(youtube.requests, "post", post)
    monkeypatch.setattr(youtube.requests, "put", put)
    assert youtube.upload(video, "T<b>" + "x" * 200, "D >", "private", "tok") == "vid123"
    assert sent["meta"]["status"]["privacyStatus"] == "private" and len(sent["meta"]["snippet"]["title"]) == 100
    assert "<" not in sent["meta"]["snippet"]["title"] and ">" not in sent["meta"]["snippet"]["description"]
    assert sent["headers"]["Authorization"] == "Bearer tok" and sent["body"] == b"x" * 10


def test_upload_errors_are_readable(monkeypatch, tmp_path):
    video = tmp_path / "c.mp4"
    video.write_bytes(b"x")
    monkeypatch.setattr(youtube.requests, "post", lambda *a, **k: Reply(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}))
    with pytest.raises(youtube.YouTubeError, match="daily upload limit"):
        youtube.upload(video, "t", "d", "private", "tok")
