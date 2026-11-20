"""Fetch thumbnails published by the Twitch and YouTube discovery APIs."""

from __future__ import annotations

from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from io import BytesIO
import re
import time
from urllib.parse import urlsplit

from PIL import Image


MAX_THUMBNAIL_BYTES = 1024 * 1024
_IO_TIMEOUT = 3.0
_TOTAL_TIMEOUT = 8.0
_TWITCH_HOST = "static-cdn.jtvnw.net"
_YOUTUBE_HOSTS = {"i.ytimg.com", "img.youtube.com"}
_TWITCH_PATH = re.compile(
    r"/previews-ttv/(live_user_[a-zA-Z0-9_]{1,25})-(?:\{width\}x\{height\}|[0-9]{1,4}x[0-9]{1,4})\.jpg"
)
_YOUTUBE_PATH = re.compile(
    r"/vi/[a-zA-Z0-9_-]{11}/(?:default|mqdefault|hqdefault|sddefault|maxresdefault)(?:_live)?\.jpg"
)
_UNAVAILABLE = "No provider thumbnail is available."


class ThumbnailError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _thumbnail_target(platform: str, url: str | None) -> tuple[str, str]:
    if not isinstance(url, str) or not url or len(url) > 300 or not url.isascii():
        raise ThumbnailError(404, _UNAVAILABLE)
    if any(ord(character) <= 32 or ord(character) == 127 for character in url):
        raise ThumbnailError(404, _UNAVAILABLE)
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ThumbnailError(404, _UNAVAILABLE) from exc
    if parsed.scheme != "https" or parsed.query or parsed.fragment:
        raise ThumbnailError(404, _UNAVAILABLE)
    host = parsed.netloc.lower()
    if platform == "twitch" and host == _TWITCH_HOST:
        match = _TWITCH_PATH.fullmatch(parsed.path)
        if match:
            return host, f"/previews-ttv/{match[1]}-960x540.jpg"
    if platform == "youtube" and host in _YOUTUBE_HOSTS and _YOUTUBE_PATH.fullmatch(parsed.path):
        return host, parsed.path
    raise ThumbnailError(404, _UNAVAILABLE)


def _timeout_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return min(_IO_TIMEOUT, remaining)


def _validate_jpeg(data: bytes) -> None:
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
        raise ThumbnailError(502, "The provider did not return a complete JPEG thumbnail.")
    try:
        with Image.open(BytesIO(data), formats=("JPEG",)) as image:
            if image.width > 1920 or image.height > 1080:
                raise ThumbnailError(502, "The provider thumbnail dimensions are too large.")
            image.load()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ThumbnailError(502, "The provider returned an unreadable JPEG thumbnail.") from exc


def fetch_live_thumbnail(platform: str, url: str | None) -> bytes:
    """Read a small JPEG from an allowed provider URL without following redirects."""
    host, path = _thumbnail_target(platform, url)
    deadline = time.monotonic() + _TOTAL_TIMEOUT
    try:
        with closing(HTTPSConnection(host, timeout=_IO_TIMEOUT)) as connection:
            connection.connect()
            socket = connection.sock
            if socket is None:
                raise OSError("Provider connection did not open.")
            socket.settimeout(_timeout_left(deadline))
            connection.request("GET", path, headers={
                "Accept": "image/jpeg", "Accept-Encoding": "identity",
            })
            socket.settimeout(_timeout_left(deadline))
            with closing(connection.getresponse()) as response:
                if response.status in (404, 410):
                    raise ThumbnailError(404, _UNAVAILABLE)
                if response.status != 200:
                    raise ThumbnailError(502, "The provider thumbnail could not be fetched.")
                content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                content_encoding = response.getheader("Content-Encoding", "identity").strip().lower()
                if content_type != "image/jpeg" or content_encoding != "identity":
                    raise ThumbnailError(502, "The provider did not return a JPEG thumbnail.")
                expected = response.length
                if expected is not None and expected > MAX_THUMBNAIL_BYTES:
                    raise ThumbnailError(502, "The provider thumbnail is too large.")
                buffer = bytearray()
                while not response.isclosed():
                    socket.settimeout(_timeout_left(deadline))
                    chunk = response.read1(min(64 * 1024, MAX_THUMBNAIL_BYTES + 1 - len(buffer)))
                    if not chunk:
                        break
                    buffer.extend(chunk)
                    if len(buffer) > MAX_THUMBNAIL_BYTES:
                        raise ThumbnailError(502, "The provider thumbnail is too large.")
                _timeout_left(deadline)
                if expected is not None and len(buffer) != expected:
                    raise ThumbnailError(502, "The provider returned an incomplete thumbnail.")
    except TimeoutError:
        raise ThumbnailError(504, "The provider thumbnail request timed out.") from None
    except (OSError, HTTPException):
        raise ThumbnailError(502, "Could not reach the provider thumbnail service.") from None

    thumbnail = bytes(buffer)
    _validate_jpeg(thumbnail)
    return thumbnail
