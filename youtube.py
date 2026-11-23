"""Upload clips to YouTube with Google's device sign-in (open google.com/device, type a code).

The device flow needs no redirect address, so it works from Codespaces and an iPad. It only allows
the broad `youtube` permission, not `youtube.upload`.
"""
from __future__ import annotations

from pathlib import Path

import requests

DEVICE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
SCOPE = "https://www.googleapis.com/auth/youtube"
GAMING = "20"  # YouTube category id


class YouTubeError(Exception):
    """The message is safe to show to the person."""


def _post(url: str, **kwargs) -> requests.Response:
    try:
        return requests.post(url, timeout=(10, 60), allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise YouTubeError("Could not reach Google. Check the connection and try again.") from None


def _reason(response: requests.Response) -> str:
    try:
        error = response.json()["error"]
        reason = error["errors"][0]["reason"] if isinstance(error, dict) else error
        return str(reason)
    except (ValueError, KeyError, IndexError, TypeError):
        return f"HTTP {response.status_code}"


def start_login(client_id: str) -> dict:
    """Returns user_code, verification_url, device_code, interval, expires_in."""
    response = _post(DEVICE_URL, data={"client_id": client_id, "scope": SCOPE})
    if response.status_code != 200:
        raise YouTubeError(f"Google refused the sign-in request ({_reason(response)}). "
                           "Check YOUTUBE_CLIENT_ID and that the client type is 'TVs and Limited Input devices'.")
    return response.json()


def check_login(client_id: str, client_secret: str, device_code: str) -> str:
    """Refresh token once the person has approved, "" while they have not yet."""
    response = _post(TOKEN_URL, data={
        "client_id": client_id, "client_secret": client_secret, "device_code": device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
    if response.status_code == 200:
        return response.json().get("refresh_token", "")
    if _reason(response) in ("authorization_pending", "slow_down"):
        return ""
    raise YouTubeError(f"Sign-in failed ({_reason(response)}). Start it again.")


def access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    response = _post(TOKEN_URL, data={
        "client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token,
        "grant_type": "refresh_token"})
    if response.status_code != 200:
        raise YouTubeError(f"YouTube sign-in expired ({_reason(response)}). Connect YouTube again.")
    return response.json()["access_token"]


def upload(path: Path, title: str, description: str, privacy: str, token: str) -> str:
    """Resumable upload; returns the new video id."""
    clean = lambda text: text.replace("<", "").replace(">", "")  # YouTube rejects angle brackets
    metadata = {"snippet": {"title": clean(title)[:100], "description": clean(description)[:5000], "categoryId": GAMING},
                "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
    size = path.stat().st_size
    start = _post(UPLOAD_URL, params={"uploadType": "resumable", "part": "snippet,status"}, json=metadata, headers={
        "Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})
    if start.status_code != 200 or not start.headers.get("Location"):
        raise YouTubeError(_upload_error(_reason(start)))
    try:
        with path.open("rb") as video:
            done = requests.put(start.headers["Location"], data=video, headers={"Content-Type": "video/mp4"},
                                timeout=(10, 600), allow_redirects=False)
    except requests.RequestException:
        raise YouTubeError("The upload was interrupted. Try again.") from None
    if done.status_code not in (200, 201):
        raise YouTubeError(_upload_error(_reason(done)))
    return done.json()["id"]


def _upload_error(reason: str) -> str:
    return {
        "quotaExceeded": "YouTube's daily upload limit for this project is used up. Try again tomorrow.",
        "uploadLimitExceeded": "This channel hit YouTube's upload limit. Try again later.",
        "forbidden": "YouTube refused the upload. Check that the Google account has a YouTube channel.",
        "unauthorized": "YouTube sign-in expired. Connect YouTube again.",
        "youtubeSignupRequired": "This Google account has no YouTube channel yet. Create one at youtube.com first.",
        "invalidTitle": "YouTube rejected the title. Edit it and try again.",
        "invalidDescription": "YouTube rejected the description. Edit it and try again.",
    }.get(reason, f"YouTube rejected the upload ({reason}).")
