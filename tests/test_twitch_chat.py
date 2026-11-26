"""Exercise read-only chat authorization, reaction selection, and live export."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as service
import twitch_chat
from chat_highlights import CapturePosition, ChatReactions
from engine import ffprobe_duration


def test_device_authorization_validates_scope_and_saves_private_tokens(tmp_path, monkeypatch):
    now = 100.0
    monkeypatch.setattr(twitch_chat, "time", SimpleNamespace(monotonic=lambda: now))
    calls = []

    def request(method, url, **options):
        calls.append((method, url, options))
        if url.endswith("/device"):
            assert options["data"] == {"client_id": "app", "scopes": "user:read:chat"}
            return SimpleNamespace(status_code=200, json=lambda: {
                "device_code": "server-only", "user_code": "1234-ABCD", "expires_in": 300,
                "interval": 5, "verification_uri": "https://www.twitch.tv/activate?public-client-id=app",
            })
        if url.endswith("/token"):
            assert options["data"]["device_code"] == "server-only"
            assert options["data"]["scopes"] == "user:read:chat"
            if now == 100.0:
                return SimpleNamespace(status_code=400, json=lambda: {"message": "authorization_pending"})
            return SimpleNamespace(status_code=200, json=lambda: {
                "access_token": "private-access", "refresh_token": "private-refresh",
            })
        assert options["headers"] == {"Authorization": "OAuth private-access"}
        return SimpleNamespace(status_code=200, json=lambda: {
            "client_id": "app", "scopes": ["user:read:chat"], "user_id": "42", "expires_in": 1200,
        })

    monkeypatch.setattr(twitch_chat, "_request", request)
    path = tmp_path / "chat_tokens.json"
    auth = twitch_chat.TwitchChatAuth("app", "secret", path)
    assert auth.start() == {
        "user_code": "1234-ABCD", "verification_uri": "https://www.twitch.tv/activate?public-client-id=app",
    }
    assert auth.poll() == {"pending": True}
    assert auth.poll() == {"pending": True} and len(calls) == 2
    now += 5
    assert auth.poll() == {"connected": True}
    assert auth.token().user_id == "42"
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    assert twitch_chat.TwitchChatAuth("app", "secret", path).connected
    assert not twitch_chat.TwitchChatAuth("different-app", "secret", path).connected


def test_chat_finish_retries_exchange_and_recovers_saved_approval(tmp_path, monkeypatch):
    now = 100.0
    monkeypatch.setattr(twitch_chat, "time", SimpleNamespace(monotonic=lambda: now))
    requests = []

    def request(method, url, **options):
        stage = url.rsplit("/", 1)[-1]
        requests.append(stage)
        if stage == "device":
            return SimpleNamespace(status_code=200, json=lambda: {
                "device_code": "server-only", "user_code": "ABCD1234", "expires_in": 300,
                "interval": 5, "verification_uri": "https://www.twitch.tv/activate",
            })
        if stage == "token":
            assert options["data"]["device_code"] == "server-only"
            if requests.count("token") == 1:
                return SimpleNamespace(status_code=502)
            return SimpleNamespace(status_code=200, json=lambda: {
                "access_token": "private-access", "refresh_token": "private-refresh",
            })
        assert options["headers"] == {"Authorization": "OAuth private-access"}
        if requests.count("validate") == 1:
            return SimpleNamespace(status_code=503)
        return SimpleNamespace(status_code=200, json=lambda: {
            "client_id": "app", "scopes": ["user:read:chat"], "user_id": "42", "expires_in": 1200,
        })

    monkeypatch.setattr(twitch_chat, "_request", request)
    path = tmp_path / "chat_tokens.json"
    auth = twitch_chat.TwitchChatAuth("app", "secret", path)
    monkeypatch.setattr(service, "twitch_chat_auth", auth)
    client = TestClient(service.app)
    assert client.post("/api/twitch/chat/connect").json()["user_code"] == "ABCD1234"

    failure = client.post("/api/twitch/chat/finish")
    assert failure.status_code == 424
    assert "exchange the chat code (HTTP 502)" in failure.json()["detail"]
    assert client.post("/api/twitch/chat/connect").json()["user_code"] == "ABCD1234"
    now += 5

    failure = client.post("/api/twitch/chat/finish")
    assert failure.status_code == 424
    assert "Twitch has issued the chat token" in failure.json()["detail"]
    assert "private-" not in failure.text
    assert not auth.connected
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600

    restarted = twitch_chat.TwitchChatAuth("app", "secret", path)
    monkeypatch.setattr(service, "twitch_chat_auth", restarted)
    assert not restarted.connected
    assert client.post("/api/twitch/chat/connect").json() == {"needs_finish": True}
    assert client.post("/api/twitch/chat/finish").json() == {"connected": True}
    assert client.post("/api/twitch/chat/finish").json() == {"connected": True}
    assert restarted.token().user_id == "42"
    assert requests == ["device", "token", "token", "validate", "validate"]
    assert client.post("/api/twitch/chat/connect").json()["user_code"] == "ABCD1234"
    assert requests[-1] == "device"


def test_eventsub_delivers_requested_channel_and_uses_reconnect_session(monkeypatch):
    def envelope(kind, payload):
        return json.dumps({"metadata": {"message_type": kind}, "payload": payload})

    def welcome(session_id):
        return envelope("session_welcome", {"session": {"id": session_id, "keepalive_timeout_seconds": 10}})

    def message(channel_id, user, text):
        return envelope("notification", {"event": {
            "broadcaster_user_id": channel_id, "chatter_user_id": user, "message": {"text": text},
        }})

    class FakeSocket:
        def __init__(self, frames):
            self.frames = iter(frames)
            self.closed = False

        def settimeout(self, timeout):
            assert timeout == 1

        def recv(self):
            return next(self.frames)

        def close(self, **kwargs):
            self.closed = True

    reconnect = "wss://eventsub.wss.twitch.tv/ws?reconnect=1"
    first = FakeSocket([
        welcome("first"), message("999", "5", "wrong channel"), message("24", "5", "OMG"),
        envelope("session_reconnect", {"session": {"reconnect_url": reconnect}}),
    ])
    second = FakeSocket([welcome("second"), message("24", "6", "LUL")])
    monkeypatch.setattr(twitch_chat, "_connect",
                        lambda url: {"wss://eventsub.wss.twitch.tv/ws": first, reconnect: second}[url])
    subscriptions = []

    def request(method, url, **options):
        assert options["headers"] == {"Client-Id": "app", "Authorization": "Bearer access"}
        if url.endswith("/users"):
            assert options["params"] == {"login": "creator"}
            return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "24"}]})
        subscriptions.append(options["json"])
        return SimpleNamespace(status_code=202)

    monkeypatch.setattr(twitch_chat, "_request", request)
    auth = SimpleNamespace(client_id="app", token=lambda: twitch_chat.ChatToken("access", "refresh", "42", float("inf")))
    messages = []
    twitch_chat.read_twitch_chat(auth, "creator", keep_running=lambda: len(messages) < 2,
                                on_connected=lambda: None, on_message=lambda *msg: messages.append(msg))
    assert messages == [("5", "OMG"), ("6", "LUL")]
    assert subscriptions == [{
        "type": "channel.chat.message", "version": "1",
        "condition": {"broadcaster_user_id": "24", "user_id": "42"},
        "transport": {"method": "websocket", "session_id": "first"},
    }]
    assert first.closed and second.closed


def test_reaction_burst_requires_distinct_viewers_and_waits_for_recorded_context():
    now = 10.0
    reactions = ChatReactions(lambda: now)
    reactions.set_connection("listening")
    reactions.observe("early", "hello everyone", None)
    assert reactions.snapshot()["messages"] == 1 and not reactions.snapshot()["video_clock"]
    for _ in range(15):
        reactions.observe("same-user", "LUL 😂", 46)
    reactions.observe("unrelated", "hello everyone", 46)
    now += 2
    assert reactions.take_ready(90, finished=False) == []
    for user, message in (("2", "OMG"), ("3", "no way"), ("4", "💀"), ("5", "OMEGALUL")):
        reactions.observe(user, message, 48)
    now += 2
    assert reactions.take_ready(55, finished=False) == []
    [burst] = reactions.take_ready(70, finished=False)
    assert burst.at == 44
    assert burst.viewers == 5
    assert reactions.take_ready(90, finished=False) == []
    status = reactions.snapshot()
    assert status["messages"] == 21 and status["reaction_messages"] == 19
    assert status["viewers"] == 5 and status["required_viewers"] == 4


def test_busy_chat_compares_distinct_viewers_with_its_own_baseline():
    now = 10
    reactions = ChatReactions(lambda: now)
    # The same 20 viewers often send the same emote over successive buckets.
    # They should count as 20 distinct viewers, even in a busy six-second window.
    for _ in range(17):
        for user in range(20):
            reactions.observe(str(user), "KEKW", now)
        now += 2
    reactions.take_ready(100, finished=False)
    assert reactions.snapshot()["required_viewers"] == 35
    for user in range(40):
        reactions.observe(str(user), "hahahaha 😂", 90)
    now += 2
    [burst] = reactions.take_ready(130, finished=False)
    assert burst.viewers == 40


def test_normal_wobble_in_a_mid_size_chat_is_not_a_burst():
    now = 10
    reactions = ChatReactions(lambda: now)
    for _ in range(17):
        for user in range(10):
            reactions.observe(str(user), "KEKW", now)
        now += 2
    reactions.take_ready(100, finished=False)
    required = reactions.snapshot()["required_viewers"]
    assert required > 15  # the old flat 1.5x rule would have cut a clip at 15
    for user in range(15):
        reactions.observe(str(user), "hahahaha 😂", 90)
    now += 2
    assert reactions.take_ready(130, finished=False) == []


def test_growing_burst_keeps_its_start_and_reports_its_peak():
    now = 10.0
    reactions = ChatReactions(lambda: now)
    for user in range(5):
        reactions.observe(str(user), "KEKW", 48)
    now += 2
    reactions.take_ready(60, finished=False)
    for user in range(5, 13):
        reactions.observe(str(user), "KEKW", 50)
    now += 2
    assert reactions.take_ready(60, finished=False) == []
    [burst] = reactions.take_ready(70, finished=False)
    assert (burst.at, burst.viewers, burst.score) == (44, 13, 1.0)


def test_bot_commands_are_not_reactions():
    now = 10.0
    reactions = ChatReactions(lambda: now)
    for user in range(8):
        reactions.observe(str(user), "!lol", 48)
        reactions.observe(str(user), "!clip it", 48)
    now += 2
    assert reactions.take_ready(90, finished=False) == []
    assert reactions.snapshot()["reaction_messages"] == 0


def test_explicit_clip_requests_from_three_people_trigger_even_in_a_quiet_chat():
    now = 10
    reactions = ChatReactions(lambda: now)
    for _ in range(6):
        reactions.observe("1", "clip it", 32)
    now += 2
    assert reactions.take_ready(80, finished=False) == []
    reactions.observe("2", "clip that!", 34)
    reactions.observe("3", "Someone clip this", 34)
    now += 2
    [burst] = reactions.take_ready(80, finished=False)
    assert burst.viewers == 3


def wait_for(check, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(.05)
    return None


def test_watchlist_chat_mode_exports_cross_segment_reel_without_gemini(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "chat.sqlite3")
    monkeypatch.setattr(service, "CHUNKS", tmp_path / "recordings")
    monkeypatch.setattr(service, "CLIPS", tmp_path / "clips")
    monkeypatch.setattr(service, "stop_event", threading.Event())
    monkeypatch.setattr(service, "LIVE_SEGMENT_SECONDS", 30)
    monkeypatch.setattr(service, "TWITCH_ID", "test-app")
    monkeypatch.setattr(service, "TWITCH_SECRET", "test-secret")
    monkeypatch.setattr(service, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(service, "notification", lambda _: None)
    monkeypatch.setattr(service, "twitch_live", lambda _: {
        "id": "chat-broadcast", "url": "https://www.twitch.tv/creator", "title": "Synthetic stream",
    })
    monkeypatch.setattr(service, "make_quality_highlights", lambda *args, **kw: pytest.fail("Chat used Gemini"))
    service.setup_db()

    source = tmp_path / "synthetic.ts"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=12:duration=96",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=96",
        "-c:v", "libx264", "-g", "12", "-sc_threshold", "0", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", "-f", "mpegts", "-muxrate", "600k", str(source),
    ], check=True, timeout=30)
    position = CapturePosition()
    now = 10.0
    monkeypatch.setattr(service, "CapturePosition", lambda: position)
    monkeypatch.setattr(service, "ChatReactions", lambda **options: ChatReactions(lambda: now, **options))
    reacted = threading.Event()

    def simulated_chat(auth, handle, *, keep_running, on_connected, on_message):
        nonlocal now
        assert handle == "creator"
        on_connected()
        if wait_for(lambda: (position.seconds or 0) >= 29, 10):
            for number, message in enumerate(("OMG", "no way", "😂", "LUL", "clip it")):
                on_message(str(number + 1), message)
            now += 2
            reacted.set()
        while keep_running():
            time.sleep(.05)

    monkeypatch.setattr(service, "read_twitch_chat", simulated_chat)
    send_more, finish = tmp_path / "send-more", tmp_path / "finish"
    producer = """
import sys
import time
from pathlib import Path

source, send_more, finish = map(Path, sys.argv[1:])
data = source.read_bytes()
first, second = (int(len(data) * fraction) // 188 * 188 for fraction in (.38, .78))
for i in range(0, first, 188 * 400):
    sys.stdout.buffer.write(data[i:min(first, i + 188 * 400)])
    sys.stdout.buffer.flush()
    time.sleep(.09)
while not send_more.exists():
    time.sleep(.025)
sys.stdout.buffer.write(data[first:second])
sys.stdout.buffer.flush()
while not finish.exists():
    time.sleep(.025)
sys.stdout.buffer.write(data[second:])
"""
    popen = subprocess.Popen

    def simulated_streamlink(command, *args, **kwargs):
        if list(command[1:3]) == ["-m", "streamlink"]:
            command = [sys.executable, "-u", "-c", producer, str(source), str(send_more), str(finish)]
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(service.subprocess, "Popen", simulated_streamlink)
    client = TestClient(service.app)
    job_id = None
    try:
        assert client.post("/api/channels", data={
            "platform": "twitch", "creator": "creator", "rights": "true", "quality_ai": "true",
            "layout": "stack", "facecam_crop": "[0.04, 0.05, 0.3, 0.35]",
        }).status_code == 200
        [channel] = client.get("/api/overview").json()["channels"]
        uri = f"/api/channels/{channel['id']}/settings"
        assert client.post(uri, data={"chat_reactions": "true"}).status_code == 200
        [channel] = client.get("/api/overview").json()["channels"]
        assert channel["chat_reactions"] and not channel["quality_ai"]
        service.run_channel_check(channel["id"])
        [job] = service.select("SELECT id,status,quality_ai FROM jobs")
        job_id = job["id"]
        assert not job["quality_ai"]
        assert reacted.wait(timeout=12), f"Recording position {position.seconds!r} did not reach chat"
        [running] = client.get("/api/overview").json()["jobs"]
        assert running["chat"]["state"] == "listening"
        assert running["chat"]["messages"] == running["chat"]["reaction_messages"] == 5
        assert running["chat"]["video_clock"]
        send_more.touch()
        clips = wait_for(lambda: client.get("/api/overview").json()["clips"])
        assert clips, service.select("SELECT stage,message FROM activity_events ORDER BY id DESC LIMIT 8")
        [clip] = clips
        assert clip["start"] < 30 < clip["start"] + clip["duration"]
        assert clip["duration"] == 35
        assert clip["reason"].startswith("5 different viewers")
        assert service.select("SELECT status FROM jobs WHERE id=?", (job_id,))[0]["status"] == "recording"
        download = client.get(f"/api/clips/{clip['id']}/download")
        assert download.status_code == 200, download.text
        output = tmp_path / "reel.mp4"
        output.write_bytes(download.content)
        assert 34.8 <= ffprobe_duration(output) <= 35.2
        metadata = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,width,height", "-of", "json", str(output),
        ])
        assert json.loads(metadata)["streams"] == [{"codec_name": "h264", "width": 720, "height": 1280}]
        assert client.post(uri, data={"quality_ai": "true"}).status_code == 200
        [updated] = client.get("/api/overview").json()["channels"]
        assert updated["quality_ai"] and not updated["chat_reactions"]
        assert client.post(uri, data={"quality_ai": "false"}).status_code == 200
    finally:
        send_more.touch()
        finish.touch()
        if job_id:
            wait_for(lambda: service.select("SELECT id FROM jobs WHERE id=? AND status IN ('done','failed','cancelled')",
                                            (job_id,)))
        client.close()


def _replay(messages, **options):
    now = 0.0
    chat = ChatReactions(lambda: now, **options)
    for t, user, text in messages:
        now = t
        chat.observe(user, text, t)
    return chat.take_ready(0, finished=True)


def test_action_words_and_any_spike_modes_catch_gta_style_chat():
    quiet = [(t, f"viewer{t % 3}", "nice stream") for t in range(0, 130, 6)]
    rob = [(130 + i * 0.4, f"fan{i}", "rob him now") for i in range(12)]
    messages = quiet + rob
    assert _replay(messages) == []  # no laughing words: the old behaviour misses it
    assert len(_replay(messages, words="rob, car")) == 1
    assert len(_replay(messages, anything=True)) == 1
    assert _replay(quiet + [(130 + i * 0.4, f"fan{i}", "!rob") for i in range(12)], words="rob") == []  # commands never count
    assert _replay([(1, "a", "robbery")], words="rob") == []  # whole words only
