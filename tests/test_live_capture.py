"""Exercise real live recording and MP4 export without contacting providers."""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as service
import quality_editor


def wait_for(check, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    return None


@pytest.mark.parametrize("quality", [False, True], ids=["local", "gemini-split-backup"])
def test_twitch_detection_publishes_vertical_clip_before_capture_ends(tmp_path, monkeypatch, quality):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "live.sqlite3")
    monkeypatch.setattr(service, "CHUNKS", tmp_path / "streamer's recordings")
    monkeypatch.setattr(service, "CLIPS", tmp_path / "clips")
    monkeypatch.setattr(service, "LIVE_SEGMENT_SECONDS", 32 if quality else 4)
    monkeypatch.setattr(service, "stop_event", threading.Event())
    monkeypatch.setattr(service, "notification", lambda message: None)
    monkeypatch.setattr(service, "twitch_live", lambda channel: {
        "id": "broadcast1", "url": "https://www.twitch.tv/test_creator", "title": "Test stream",
    })
    service.setup_db()
    service.modify(
        """INSERT INTO channels(id, platform, handle, rights, layout, facecam, quality_ai)
           VALUES (?, 'twitch', 'test_creator', 1, ?, 'bottom-right', ?)""",
        ("test-channel", "split" if quality else "blur", int(quality)),
    )
    reviewed = []
    if quality:
        monkeypatch.setattr(service, "GEMINI_API_KEY", "test-key")
        monkeypatch.setattr(service, "QUALITY_MAX_WINDOWS", 1)
        monkeypatch.setattr(service, "QUALITY_MODEL", quality_editor.DEFAULT_MODEL)
        monkeypatch.setattr(service, "QUALITY_FALLBACK_MODEL", quality_editor.DEFAULT_FALLBACK_MODEL)
        monkeypatch.setattr(quality_editor, "_REVIEW_RETRY_DELAY", 0)

        def mock_review(url, *, headers, json, **options):
            assert url.startswith("https://generativelanguage.googleapis.com/")
            assert headers["x-goog-api-key"] == "test-key"
            video = json["contents"][0]["parts"][0]
            assert video["inlineData"]["mimeType"] == "video/mp4"
            model = url.rsplit("/", 1)[-1].removesuffix(":generateContent")
            reviewed.append((model, video["videoMetadata"]["fps"]))
            if len(reviewed) == 1:
                return SimpleNamespace(status_code=503)
            if len(reviewed) == 2:
                result = (
                    '{"moments":[{"start":0.2,"payoff":4.6,"end":5.6,"score":0.9,'
                    '"label":"Synthetic payoff","reason":"The action resolves clearly.","requires_speech":false}]}'
                )
            else:
                assert len(reviewed) == 3
                result = (
                    '{"confirmed":true,"clip_start":0.2,"clip_end":28.2,'
                    '"setup":{"at":0.4,"evidence":"The player enters the arena."},'
                    '"action":{"at":4.6,"evidence":"The player makes the decisive move."},'
                    '"payoff":{"at":26.4,"evidence":"The action resolves clearly."},'
                    '"visible_evidence":"The result is shown at the top of the screen.",'
                    '"speech":{"required":false},"label":"Synthetic payoff","hook":"The final move wins","score":0.9}'
                )
            return SimpleNamespace(status_code=200, json=lambda: {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": result}]}}],
            })

        monkeypatch.setattr(service.requests, "post", mock_review)

    # Generate a real transport stream with regular keyframes. The substitute
    # for Streamlink supplies enough data to close one segment, then waits
    # for the test to see a clip.
    source = tmp_path / "synthetic.ts"
    source_duration = 64 if quality else 12
    subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={source_duration}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=16000:duration={source_duration}",
        "-c:v", "libx264", "-g", "12", "-sc_threshold", "0", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", "-f", "mpegts", "-muxrate", "600k", str(source),
    ], check=True, timeout=20)
    release = tmp_path / "close-stream"
    producer = """
from pathlib import Path
import sys
import time

source, release = map(Path, sys.argv[1:])
data = source.read_bytes()
boundary = int(len(data) * 0.60) // 188 * 188
sys.stdout.buffer.write(data[:boundary])
sys.stdout.buffer.flush()
while not release.exists():
    time.sleep(0.05)
sys.stdout.buffer.write(data[boundary:])
"""
    popen = subprocess.Popen
    connections = []

    def local_streamlink(command, *args, **kwargs):
        if len(command) >= 3 and list(command[1:3]) == ["-m", "streamlink"]:
            assert "https://www.twitch.tv/test_creator" in command
            process = popen([sys.executable, "-u", "-c", producer, str(source), str(release)],
                            *args, **kwargs)
            connections.append(process)
            return process
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(service.subprocess, "Popen", local_streamlink)
    service.run_channel_check("test-channel")
    jobs = service.select("SELECT id, status FROM jobs")
    assert len(jobs) == 1 and jobs[0]["status"] == "recording"
    job_id = jobs[0]["id"]
    try:
        clips = wait_for(lambda: service.select("SELECT * FROM clips WHERE job_id=?", (job_id,)))
        assert clips, "No clip was published while the synthetic livestream was still open"
        assert connections and connections[0].poll() is None
        assert service.select("SELECT status FROM jobs WHERE id=?", (job_id,))[0]["status"] == "recording"
        recording = next(job for job in service.overview()["jobs"] if job["id"] == job_id)
        assert recording["capture_started"]
        client = TestClient(service.app)
        response = client.get(f"/api/clips/{clips[0]['id']}/download")
        assert response.status_code == 200, response.text
        if quality:
            assert clips[0]["title"] == "Synthetic payoff"
            assert clips[0]["reason"] == "The action resolves clearly."
            assert clips[0]["duration"] == 28
            cuts = client.get(f"/api/clips/{clips[0]['id']}/cuts").json()
            assert cuts["segments"][0]["stream_start"] == 0.2
            assert cuts["segments"][0]["verification"]["payoff"]["at"] == 26.4
            events = service.select("SELECT stage,message FROM activity_events WHERE job_id=?", (job_id,))
            [retry] = [event for event in events if event["stage"] == "review_retry"]
            assert "HTTP 503" in retry["message"]
            assert quality_editor.DEFAULT_FALLBACK_MODEL in retry["message"]
            assert not any(event["stage"] == "review_error" for event in events)
        output = tmp_path / "download.mp4"
        output.write_bytes(response.content)
        dimensions = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", str(output),
        ], check=True, capture_output=True, timeout=10)
        assert json.loads(dimensions.stdout)["streams"] == [{"width": 720, "height": 1280}]
    finally:
        release.touch()
        finished = wait_for(lambda: service.select(
            "SELECT status, recording, error FROM jobs "
            "WHERE id=? AND status IN ('done','failed','interrupted','cancelled')",
            (job_id,),
        ), timeout=45)
        if not finished:
            service.request_job_stop(job_id)

    assert finished and finished[0]["status"] == "done", finished
    assert Path(finished[0]["recording"]).is_file()
    if quality:
        assert reviewed == [
            (quality_editor.DEFAULT_MODEL, 1),
            (quality_editor.DEFAULT_FALLBACK_MODEL, 1),
            (quality_editor.DEFAULT_FALLBACK_MODEL, 2),
        ]
        assert "review paused" in finished[0]["error"]


def test_youtube_sign_in_error_is_visible_without_recorded_footage(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "live.sqlite3")
    monkeypatch.setattr(service, "CHUNKS", tmp_path / "recordings")
    monkeypatch.setattr(service, "CLIPS", tmp_path / "clips")
    monkeypatch.setattr(service, "stop_event", threading.Event())
    service.setup_db()
    service.modify(
        "INSERT INTO jobs(id, platform, creator, status) VALUES (?, 'youtube', 'creator', 'recording')",
        ("sign-in-required",),
    )
    capture_error = "[plugins.youtube][error] Could not get video info - LOGIN_REQUIRED: Sign in to confirm you’re not a bot"
    popen = subprocess.Popen

    def rejected_streamlink(command, *args, **kwargs):
        if list(command[1:3]) == ["-m", "streamlink"]:
            command = [
                sys.executable, "-c",
                "import sys; print(sys.argv[1], file=sys.stderr); sys.exit(1)",
                capture_error,
            ]
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(service.subprocess, "Popen", rejected_streamlink)
    service.record_job("sign-in-required", "https://www.youtube.com/watch?v=synthetic", "creator")
    [job] = service.select("SELECT status, error, recording FROM jobs")
    assert job["status"] == "failed"
    assert job["error"].startswith("YouTube required sign-in or verification. No footage was recorded.")
    assert capture_error in job["error"]
    assert not job["recording"]
    assert not service.select("SELECT id FROM clips")
