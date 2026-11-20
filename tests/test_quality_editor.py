"""Exercise quality review without sending footage or credentials to Gemini."""
import base64
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import quality_editor as editor
from engine import ProcessingError, ffprobe_duration


def response(moments):
    return SimpleNamespace(
        status_code=200,
        json=lambda: {"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"text": "model thoughts", "thought": True},
            {"text": json.dumps({"moments": moments})},
        ]}}]},
    )


def moment(start, payoff, end, score=.9):
    return {
        "start": start, "payoff": payoff, "end": end, "score": score,
        "label": "Last-second finish", "reason": "The result appears before the reaction ends.",
    }


def test_quality_preview_has_audio_and_exports_original_source(tmp_path, monkeypatch):
    source = tmp_path / "recording.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=12:duration=8",
        "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=8000:duration=8",
        "-c:v", "libx264", "-c:a", "aac", "-shortest", str(source),
    ], check=True, timeout=30)
    posts = []

    def fake_post(url, *, headers, json, timeout, allow_redirects):
        assert url == f"https://generativelanguage.googleapis.com/v1beta/models/{editor.DEFAULT_MODEL}:generateContent"
        assert headers["x-goog-api-key"] == "test-key"
        assert not allow_redirects
        assert timeout == (10, 120)
        video = json["contents"][0]["parts"][0]
        assert video["inlineData"]["mimeType"] == "video/mp4"
        assert video["videoMetadata"]["fps"] == 2
        assert json["generationConfig"]["responseMimeType"] == "application/json"
        preview = tmp_path / "consented-preview.mp4"
        preview.write_bytes(base64.b64decode(video["inlineData"]["data"], validate=True))
        probe = subprocess.run([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", str(preview),
        ], check=True, capture_output=True, text=True, timeout=15)
        assert set(probe.stdout.splitlines()) == {"audio", "video"}
        assert 7.9 <= ffprobe_duration(preview) <= 8.2
        posts.append(url)
        return response([moment(.5, 5, 7)])

    monkeypatch.setattr(editor.requests, "post", fake_post)
    clips = editor.make_quality_highlights(source, tmp_path / "clips", "Creator", "test-key")
    [clip] = clips
    assert len(posts) == 1
    assert clip["start"] == .5
    assert clip["title"] == "Last-second finish"
    assert 6.3 <= ffprobe_duration(Path(clip["path"])) <= 6.7
    data = json.loads((tmp_path / "clips" / "cut_list.json").read_text())
    assert data["reviewed_intervals"] == [{"start": 0.0, "duration": 8.0}]
    assert data["segments"][0]["payoff"] == 5


def test_quality_rejects_invalid_and_duplicate_clips_and_maps_excerpt_offsets():
    ranges = editor._source_ranges(650)
    assert ranges == [(0, 50), (300, 50), (600, 50)]
    timeline = [editor.PreviewInterval(start, index * 50, length)
                for index, (start, length) in enumerate(ranges)]
    selected = editor._valid_moments([
        moment(48, 52, 58, .99),  # Crosses into a non-contiguous source excerpt.
        moment(53, 58, 63, .94),
        moment(55, 58, 62, .89),  # Duplicate event.
        moment(104, 109, 112, .83),
        moment(15, 19, 21, .45),
        moment(True, 7, 10),
        moment(-2, 5, 10),
        moment(144, 147, 154),
        moment(21, 26.8, 27),
        moment(25, float("nan"), 38),
    ], timeline, 3)
    assert [(item["start"], item["payoff"], item["duration"]) for item in selected] == [
        (303, 308, 10), (604, 609, 8),
    ]


def test_no_result_keeps_review_coverage_without_rendering(tmp_path, monkeypatch):
    preview = tmp_path / "preview.mp4"
    preview.write_bytes(b"mock MP4")
    monkeypatch.setattr(editor, "ffprobe_duration", lambda path: 35)
    monkeypatch.setattr(editor, "_make_preview",
                        lambda *_: (preview, [editor.PreviewInterval(0, 0, 35)]))
    monkeypatch.setattr(editor.requests, "post", lambda *args, **kwargs: response([]))

    def reject_render(*args, **kwargs):
        pytest.fail("An empty quality review must not create a filler clip")

    monkeypatch.setattr(editor, "render_short", reject_render)
    out = tmp_path / "clips"
    assert editor.make_quality_highlights(tmp_path / "source.mp4", out, "Creator", "test-key") == []
    data = json.loads((out / "cut_list.json").read_text())
    assert data["reviewed_intervals"] == [{"start": 0, "duration": 35}]
    assert data["segments"] == []


def test_quality_error_does_not_expose_provider_details(tmp_path, monkeypatch):
    preview = tmp_path / "preview.mp4"
    preview.write_bytes(b"mock MP4")

    def rejected(*args, **kwargs):
        raise requests.RequestException("connection failed with super-secret-key")

    monkeypatch.setattr(editor.requests, "post", rejected)
    with pytest.raises(ProcessingError, match="Could not reach Gemini") as failure:
        editor._review(preview, [editor.PreviewInterval(0, 0, 35)], "super-secret-key",
                       editor.DEFAULT_MODEL, 1)
    assert "super-secret-key" not in str(failure.value)
    assert failure.value.__suppress_context__


def test_connection_check_requests_only_model_metadata(monkeypatch):
    calls = []

    def fake_get(url, *, headers, timeout, allow_redirects):
        assert url == f"https://generativelanguage.googleapis.com/v1beta/models/{editor.DEFAULT_MODEL}"
        assert headers == {"x-goog-api-key": "test-key"}
        assert timeout == (5, 10)
        assert not allow_redirects
        calls.append(url)
        return SimpleNamespace(status_code=200, json=lambda: {
            "name": f"models/{editor.DEFAULT_MODEL}",
            "supportedGenerationMethods": ["generateContent", "countTokens"],
        })

    monkeypatch.setattr(editor.requests, "get", fake_get)
    assert editor.check_quality_connection(" test-key ") is None
    assert len(calls) == 1


@pytest.mark.parametrize(("api_key", "model", "message"), [
    (" ", editor.DEFAULT_MODEL, "Set GEMINI_API_KEY"),
    ("test-key", "gemini-../wrong-server", "Set QUALITY_MODEL"),
])
def test_connection_check_validates_settings_before_connecting(monkeypatch, api_key, model, message):
    monkeypatch.setattr(editor.requests, "get",
                        lambda *args, **kwargs: pytest.fail("Invalid settings reached the network"))
    with pytest.raises(ProcessingError, match=message):
        editor.check_quality_connection(api_key, model)


@pytest.mark.parametrize(("status", "message"), [
    (400, "rejected the connection check"),
    (401, "did not accept the configured API key"),
    (403, "denied access"),
    (404, "could not find the configured model"),
    (429, "quota or rate limit"),
    (500, "connection check failed"),
])
def test_connection_check_sanitizes_http_errors(monkeypatch, status, message):
    def unexpected_json():
        pytest.fail("A failed provider response may contain secrets and must not be read")

    monkeypatch.setattr(editor.requests, "get", lambda *args, **kwargs: SimpleNamespace(
        status_code=status, json=unexpected_json,
    ))
    with pytest.raises(ProcessingError, match=message):
        editor.check_quality_connection("test-key")


def test_connection_check_sanitizes_transport_errors(monkeypatch):
    def unreachable(*args, **kwargs):
        raise requests.Timeout("transport error includes test-key")

    monkeypatch.setattr(editor.requests, "get", unreachable)
    with pytest.raises(ProcessingError, match="connection check timed out") as failure:
        editor.check_quality_connection("test-key")
    assert "test-key" not in str(failure.value)
    assert failure.value.__suppress_context__


@pytest.mark.parametrize(("metadata", "message"), [
    ({"supportedGenerationMethods": ["countTokens"]}, "does not support generateContent"),
    ({"supportedGenerationMethods": "generateContent"}, "valid model capabilities"),
    ({}, "valid model capabilities"),
])
def test_connection_check_requires_generation_support(monkeypatch, metadata, message):
    monkeypatch.setattr(editor.requests, "get", lambda *args, **kwargs: SimpleNamespace(
        status_code=200, json=lambda: metadata,
    ))
    with pytest.raises(ProcessingError, match=message):
        editor.check_quality_connection("test-key")
