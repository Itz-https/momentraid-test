from http.client import HTTPSConnection
from io import BytesIO
import re

from PIL import Image
import pytest

import provider_preview


TWITCH_URL = "https://static-cdn.jtvnw.net/previews-ttv/live_user_creator-{width}x{height}.jpg"
YOUTUBE_URL = "https://i.ytimg.com/vi/abcdefghijk/hqdefault_live.jpg"


class WireSocket:
    """Exercise Python's HTTP parsing without reaching a platform."""

    def __init__(self, wire_response):
        self.wire_response = wire_response
        self.sent = b""
        self.timeout = None

    def makefile(self, _mode):
        return BytesIO(self.wire_response)

    def sendall(self, data):
        self.sent += data

    def settimeout(self, timeout):
        self.timeout = timeout

    def close(self):
        pass


@pytest.fixture
def jpeg():
    buffer = BytesIO()
    Image.new("RGB", (32, 18), (0, 128, 255)).save(buffer, format="JPEG")
    return buffer.getvalue()


def use_wire_response(monkeypatch, body=b"", *, status=200, headers=None, length=True):
    headers = {"Content-Type": "image/jpeg", **(headers or {})}
    if length:
        headers.setdefault("Content-Length", str(len(body)))
    header_block = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    wire = f"HTTP/1.0 {status} Test\r\n{header_block}\r\n".encode("ascii") + body
    seen = []

    class FakeConnection(HTTPSConnection):
        def connect(self):
            self.sock = WireSocket(wire)
            seen.append((self.host, self.sock))

    monkeypatch.setattr(provider_preview, "HTTPSConnection", FakeConnection)
    return seen


@pytest.mark.parametrize(
    "platform,url,host,path",
    [
        ("twitch", TWITCH_URL, "static-cdn.jtvnw.net", "/previews-ttv/live_user_creator-960x540.jpg"),
        ("twitch", TWITCH_URL.replace("{width}x{height}", "320x180"), "static-cdn.jtvnw.net",
         "/previews-ttv/live_user_creator-960x540.jpg"),
        ("youtube", YOUTUBE_URL, "i.ytimg.com", "/vi/abcdefghijk/hqdefault_live.jpg"),
        ("youtube", "https://img.youtube.com/vi/abcdefghijk/maxresdefault.jpg",
         "img.youtube.com", "/vi/abcdefghijk/maxresdefault.jpg"),
    ],
)
def test_fetches_only_official_jpeg_target(monkeypatch, jpeg, platform, url, host, path):
    calls = use_wire_response(monkeypatch, jpeg)
    assert provider_preview.fetch_live_thumbnail(platform, url) == jpeg
    [(actual_host, socket)] = calls
    assert actual_host == host
    assert socket.sent.startswith(f"GET {path} HTTP/1.1\r\n".encode("ascii"))
    assert b"Accept: image/jpeg" in socket.sent
    assert 0 < socket.timeout <= 3


@pytest.mark.parametrize(
    "platform,url",
    [
        ("twitch", None),
        ("twitch", TWITCH_URL.replace("https:", "http:")),
        ("twitch", TWITCH_URL.replace("static-cdn.jtvnw.net", "static-cdn.jtvnw.net.attacker.invalid")),
        ("twitch", TWITCH_URL.replace("static-cdn.jtvnw.net", "attacker.invalid@static-cdn.jtvnw.net")),
        ("twitch", TWITCH_URL.replace("static-cdn.jtvnw.net", "static-cdn.jtvnw.net:444")),
        ("twitch", TWITCH_URL.replace("creator", "%2e%2e%2fpath")),
        ("twitch", TWITCH_URL + "?arbitrary=abc"),
        ("twitch", YOUTUBE_URL),
        ("youtube", YOUTUBE_URL.replace("hqdefault_live.jpg", "../hqdefault_live.jpg")),
        ("youtube", YOUTUBE_URL.replace("abcdefghijk", "shortid")),
        ("youtube", "https://i.ytimg.com/vi_webp/abcdefghijk/maxresdefault.webp"),
    ],
)
def test_rejects_unapproved_urls_without_contact(monkeypatch, platform, url):
    calls = use_wire_response(monkeypatch)
    with pytest.raises(provider_preview.ThumbnailError) as error:
        provider_preview.fetch_live_thumbnail(platform, url)
    assert error.value.status == 404
    assert not calls


def test_does_not_follow_redirects(monkeypatch):
    calls = use_wire_response(monkeypatch, status=302, headers={"Location": "https://127.0.0.1/file.jpg"})
    with pytest.raises(provider_preview.ThumbnailError) as error:
        provider_preview.fetch_live_thumbnail("twitch", TWITCH_URL)
    assert error.value.status == 502
    assert [host for host, _ in calls] == ["static-cdn.jtvnw.net"]


@pytest.mark.parametrize("status", [404, 410])
def test_missing_or_expired_preview(monkeypatch, status):
    use_wire_response(monkeypatch, status=status)
    with pytest.raises(provider_preview.ThumbnailError) as error:
        provider_preview.fetch_live_thumbnail("youtube", YOUTUBE_URL)
    assert error.value.status == 404


@pytest.mark.parametrize("length", [False, True])
def test_caps_declared_and_streamed_bytes(monkeypatch, length):
    monkeypatch.setattr(provider_preview, "MAX_THUMBNAIL_BYTES", 128)
    use_wire_response(monkeypatch, b"X" * 129, length=length)
    with pytest.raises(provider_preview.ThumbnailError, match="too large") as error:
        provider_preview.fetch_live_thumbnail("twitch", TWITCH_URL)
    assert error.value.status == 502


@pytest.mark.parametrize(
    "headers,message",
    [
        ({"Content-Type": "text/html"}, "did not return a JPEG"),
        ({"Content-Encoding": "gzip"}, "did not return a JPEG"),
        ({}, "did not return a complete JPEG"),
        ({"Content-Length": "4096"}, "incomplete thumbnail"),
    ],
)
def test_rejects_non_image_and_truncated_response(monkeypatch, headers, message):
    use_wire_response(monkeypatch, b"<html>Not a thumbnail</html>", headers=headers)
    with pytest.raises(provider_preview.ThumbnailError, match=re.escape(message)) as error:
        provider_preview.fetch_live_thumbnail("twitch", TWITCH_URL)
    assert error.value.status == 502


def test_rejects_invalid_jpeg_with_mime_and_markers(monkeypatch):
    use_wire_response(monkeypatch, b"\xff\xd8\xfffake image\xff\xd9")
    with pytest.raises(provider_preview.ThumbnailError, match="unreadable JPEG") as error:
        provider_preview.fetch_live_thumbnail("youtube", YOUTUBE_URL)
    assert error.value.status == 502


def test_deadline_limits_reading_even_after_connection(monkeypatch, jpeg):
    use_wire_response(monkeypatch, jpeg)
    readings = iter([0, 1, 2, 9])
    monkeypatch.setattr(provider_preview.time, "monotonic", lambda: next(readings))
    with pytest.raises(provider_preview.ThumbnailError) as error:
        provider_preview.fetch_live_thumbnail("twitch", TWITCH_URL)
    assert error.value.status == 504
