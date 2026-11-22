"""Read-only Twitch device authorization and EventSub chat messages."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import requests
import websocket

_IDENTITY = "https://id.twitch.tv/oauth2"
_HELIX = "https://api.twitch.tv/helix"
_EVENTSUB = "wss://eventsub.wss.twitch.tv/ws"
_SCOPE = "user:read:chat"


class TwitchChatError(RuntimeError):
    pass


class _InvalidChatToken(TwitchChatError):
    pass


def _request(method: str, url: str, **kwargs) -> requests.Response:
    try:
        return requests.request(method, url, timeout=(5, 10), allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise TwitchChatError("Could not reach the Twitch chat service.") from None


def _json(response: requests.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise TwitchChatError(f"Twitch returned an invalid chat response (HTTP {response.status_code}).")
    return data


def _trusted_url(url: object, *, scheme: str, hosts: set[str], path: str) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme == scheme and parts.hostname in hosts and parts.path == path
                and parts.username is None and parts.password is None and parts.port in (None, 443))
    except ValueError:
        return False


@dataclass
class DeviceAuthorization:
    device_code: str = field(repr=False)
    user_code: str
    verification_uri: str
    expires_at: float
    interval: int
    next_poll: float = 0

    def instructions(self) -> dict:
        return {"user_code": self.user_code, "verification_uri": self.verification_uri}


@dataclass(frozen=True)
class ChatToken:
    access: str = field(repr=False)
    refresh: str = field(repr=False)
    user_id: str
    validated_until: float


class TwitchChatAuth:
    def __init__(self, client_id: str, secret: str, path: Path):
        self.client_id, self.secret, self.path = client_id, secret, path
        self._lock = threading.Lock()
        self._device: DeviceAuthorization | None = None
        self._token = self._load()

    @property
    def connected(self) -> bool:
        token = self._token
        return token is not None and bool(token.user_id)

    def _load(self) -> ChatToken | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            user_id = data["user_id"]
            if (self.client_id and data["client_id"] == self.client_id
                    and isinstance(user_id, str) and (not user_id or user_id.isdecimal())
                    and all(isinstance(data[key], str) and data[key] for key in ("access", "refresh"))):
                return ChatToken(data["access"], data["refresh"], user_id, 0)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _save(self, token: ChatToken) -> None:
        pending = None
        try:
            # NamedTemporaryFile creates the token file with owner-only access.
            with tempfile.NamedTemporaryFile("w", dir=self.path.parent, encoding="utf-8", delete=False) as stream:
                pending = Path(stream.name)
                json.dump({"client_id": self.client_id, "access": token.access,
                           "refresh": token.refresh, "user_id": token.user_id}, stream)
            os.replace(pending, self.path)
        except OSError:
            raise TwitchChatError("Could not save the Twitch chat connection on this server.") from None
        finally:
            if pending is not None:
                try:
                    pending.unlink(missing_ok=True)
                except OSError:
                    pass
        self._token = token

    def _clear_token(self) -> None:
        self._token = None
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def start(self) -> dict:
        if not self.client_id or not self.secret:
            raise TwitchChatError("Set the Twitch Client ID and Secret before connecting chat.")
        with self._lock:
            if self._token is not None and not self._token.user_id:
                return {"needs_finish": True}
            if self._device and time.monotonic() < self._device.expires_at:
                return self._device.instructions()
            response = _request("POST", f"{_IDENTITY}/device", data={"client_id": self.client_id, "scopes": _SCOPE})
            if response.status_code != 200:
                raise TwitchChatError(f"Twitch could not start chat authorization (HTTP {response.status_code}).")
            data = _json(response)
            uri = data.get("verification_uri")
            if (not _trusted_url(uri, scheme="https", hosts={"www.twitch.tv", "twitch.tv"}, path="/activate")
                    or any(not isinstance(data.get(key), str) or not data[key] for key in ("device_code", "user_code"))
                    or type(data.get("expires_in")) is not int or data["expires_in"] <= 0):
                raise TwitchChatError("Twitch returned invalid chat authorization instructions.")
            interval = data.get("interval", 5)
            self._device = DeviceAuthorization(
                data["device_code"], data["user_code"], uri, time.monotonic() + data["expires_in"],
                max(5, interval) if type(interval) is int else 5,
            )
            return self._device.instructions()

    def poll(self) -> dict:
        with self._lock:
            token = self._token
            if token is not None and not token.user_id:
                self._finish_token(token)
                return {"connected": True}
            device = self._device
            if device is None and token is not None:
                return {"connected": True}
            if device is None or time.monotonic() >= device.expires_at:
                self._device = None
                raise TwitchChatError("Close this window and select Connect Twitch chat to get a fresh code.")
            if time.monotonic() < device.next_poll:
                return {"pending": True}
            device.next_poll = time.monotonic() + device.interval
            response = _request("POST", f"{_IDENTITY}/token", data={
                "client_id": self.client_id, "scopes": _SCOPE, "device_code": device.device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            })
            if response.status_code == 429:
                device.next_poll += 5
                return {"pending": True}
            if response.status_code >= 500:
                raise TwitchChatError(f"Twitch could not exchange the chat code (HTTP {response.status_code}). "
                                      "Try Finish connection again.")
            data = _json(response)
            status = data.get("error") or data.get("message")
            if response.status_code == 400 and status in ("authorization_pending", "slow_down"):
                if status == "slow_down":
                    device.interval += 5
                    device.next_poll = time.monotonic() + device.interval
                return {"pending": True}
            self._device = None
            if response.status_code != 200:
                raise TwitchChatError(f"Twitch chat authorization did not complete (HTTP {response.status_code}). "
                                      "Close this window and select Connect Twitch chat for a new code.")
            token = self._read_tokens(data, user_id="")
            # The device code is single-use. Save the grant before validating it.
            self._token = token
            self._save(token)
            self._finish_token(token)
            return {"connected": True}

    def _finish_token(self, token: ChatToken) -> None:
        try:
            validated = self._validate(token.access, token.refresh)
        except _InvalidChatToken:
            self._clear_token()
            raise
        except TwitchChatError as exc:
            raise TwitchChatError(f"{exc} Twitch has issued the chat token. Try Finish connection again.") from None
        if validated is None:
            self._clear_token()
            raise TwitchChatError("The Twitch chat token expired. Close this window and select Connect Twitch chat again.")
        self._save(validated)

    def _validate(self, access: str, refresh: str) -> ChatToken | None:
        response = _request("GET", f"{_IDENTITY}/validate", headers={"Authorization": f"OAuth {access}"})
        if response.status_code == 401:
            return None
        if response.status_code != 200:
            raise TwitchChatError(f"Twitch could not validate the chat connection (HTTP {response.status_code}).")
        data = _json(response)
        scopes, user_id, lifetime = data.get("scopes"), data.get("user_id"), data.get("expires_in")
        if (data.get("client_id") != self.client_id or not isinstance(scopes, list) or _SCOPE not in scopes
                or not isinstance(user_id, str) or not user_id.isdecimal()):
            raise _InvalidChatToken("Reconnect Twitch chat to grant permission to read chat.")
        if type(lifetime) is not int or lifetime <= 15:
            return None
        return ChatToken(access, refresh, user_id, time.monotonic() + min(3600, lifetime - 15))

    @staticmethod
    def _read_tokens(data: dict, *, user_id: str) -> ChatToken:
        access, refresh = data.get("access_token"), data.get("refresh_token")
        if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
            raise TwitchChatError("Twitch did not provide a renewable chat connection.")
        return ChatToken(access, refresh, user_id, 0)

    def token(self) -> ChatToken:
        with self._lock:
            token = self._token
            if token is None or not token.user_id:
                raise TwitchChatError("Connect Twitch chat in Watchlist to enable reaction clips.")
            if time.monotonic() < token.validated_until:
                return token
            validated = self._validate(token.access, token.refresh)
            if validated is not None:
                self._token = validated
                return validated
            response = _request("POST", f"{_IDENTITY}/token", data={
                "client_id": self.client_id, "client_secret": self.secret,
                "grant_type": "refresh_token", "refresh_token": token.refresh,
            })
            if response.status_code in (400, 401, 403):
                self._clear_token()
                raise TwitchChatError("Twitch chat authorization expired. Connect Twitch chat again in Watchlist.")
            if response.status_code != 200:
                raise TwitchChatError(f"Twitch could not renew chat authorization (HTTP {response.status_code}).")
            renewed = self._read_tokens(_json(response), user_id=token.user_id)
            # Persist the rotated refresh token before another request can fail.
            self._save(renewed)
            validated = self._validate(renewed.access, renewed.refresh)
            if validated is None:
                raise TwitchChatError("The new Twitch chat connection has already expired.")
            self._token = validated
            return validated

    def revalidate(self, token: ChatToken) -> None:
        with self._lock:
            if self._token is not None and self._token.access == token.access:
                self._token = replace(self._token, validated_until=0)


def _connect(url: str):
    try:
        return websocket.create_connection(url, timeout=5, redirect_limit=0, suppress_origin=True)
    except (websocket.WebSocketException, OSError):
        raise TwitchChatError("Could not connect to Twitch live chat.") from None


def _event(connection) -> tuple[str, dict]:
    try:
        envelope = json.loads(connection.recv())
    except websocket.WebSocketTimeoutException:
        raise
    except (websocket.WebSocketException, OSError, ValueError):
        raise TwitchChatError("The Twitch live chat connection closed.") from None
    if not isinstance(envelope, dict):
        return "", {}
    metadata, payload = envelope.get("metadata"), envelope.get("payload")
    return (metadata.get("message_type", "") if isinstance(metadata, dict) else "",
            payload if isinstance(payload, dict) else {})


def _welcome(connection) -> dict:
    try:
        kind, data = _event(connection)
    except websocket.WebSocketTimeoutException:
        raise TwitchChatError("Opening a Twitch live chat session timed out.") from None
    session = data.get("session")
    if kind != "session_welcome" or not isinstance(session, dict) or not isinstance(session.get("id"), str):
        raise TwitchChatError("Twitch live chat did not open an EventSub session.")
    connection.settimeout(1)
    return session


def read_twitch_chat(auth: TwitchChatAuth, handle: str, *, keep_running: Callable[[], bool],
                     on_connected: Callable[[], None], on_message: Callable[[str, str], None]) -> None:
    """Deliver messages from a channel's EventSub subscription until stopped."""
    token = auth.token()
    headers = {"Client-Id": auth.client_id, "Authorization": f"Bearer {token.access}"}
    response = _request("GET", f"{_HELIX}/users", params={"login": handle}, headers=headers)
    if response.status_code == 401:
        auth.revalidate(token)
    data = _json(response).get("data") if response.status_code == 200 else None
    broadcaster = data[0].get("id") if isinstance(data, list) and data and isinstance(data[0], dict) else None
    if not isinstance(broadcaster, str) or not broadcaster.isdecimal():
        raise TwitchChatError(f"Twitch could not resolve the creator for chat (HTTP {response.status_code}).")
    if not keep_running():
        return

    connection = _connect(_EVENTSUB)
    try:
        session = _welcome(connection)
        if not keep_running():
            return
        response = _request("POST", f"{_HELIX}/eventsub/subscriptions", headers=headers, json={
            "type": "channel.chat.message", "version": "1",
            "condition": {"broadcaster_user_id": broadcaster, "user_id": token.user_id},
            "transport": {"method": "websocket", "session_id": session["id"]},
        })
        if response.status_code == 401:
            auth.revalidate(token)
        if response.status_code != 202:
            raise TwitchChatError(f"Twitch declined chat access (HTTP {response.status_code}). Check the chat connection in Watchlist.")
        on_connected()
        last_event = time.monotonic()
        while keep_running():
            if time.monotonic() >= token.validated_until:
                refreshed = auth.token()
                if refreshed.access != token.access:
                    return  # Reopen the subscription with the renewed token.
                token = refreshed
            try:
                kind, payload = _event(connection)
            except websocket.WebSocketTimeoutException:
                keepalive = session.get("keepalive_timeout_seconds")
                keepalive = keepalive if type(keepalive) is int and keepalive > 0 else 30
                if time.monotonic() - last_event > keepalive + 3:
                    raise TwitchChatError("Twitch chat stopped sending keepalives.") from None
                continue
            last_event = time.monotonic()
            if kind == "notification":
                event = payload.get("event")
                if not isinstance(event, dict) or event.get("broadcaster_user_id") != broadcaster:
                    continue
                message = event.get("message")
                user, content = event.get("chatter_user_id"), message.get("text") if isinstance(message, dict) else None
                if isinstance(user, str) and user.isdecimal() and isinstance(content, str) and keep_running():
                    on_message(user, content)
            elif kind == "session_reconnect":
                details = payload.get("session")
                target = details.get("reconnect_url") if isinstance(details, dict) else None
                if not _trusted_url(target, scheme="wss", hosts={"eventsub.wss.twitch.tv"}, path="/ws"):
                    raise TwitchChatError("Twitch sent an invalid chat reconnect URL.")
                replacement = _connect(target)
                try:
                    session = _welcome(replacement)
                except Exception:
                    replacement.close(timeout=0)
                    raise
                connection.close(timeout=0)
                connection = replacement
                last_event = time.monotonic()
            elif kind == "revocation":
                auth.revalidate(token)
                raise TwitchChatError("Twitch revoked access to this chat. Check the chat connection in Watchlist.")
    finally:
        connection.close(timeout=0)
