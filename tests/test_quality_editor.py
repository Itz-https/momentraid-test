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
    return model_response({"moments": moments})


def model_response(payload):
    return SimpleNamespace(
        status_code=200,
        json=lambda: {"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"text": "model thoughts", "thought": True},
            {"text": json.dumps(payload)},
        ]}}]},
    )


def moment(start, payoff, end, score=.9):
    return {
        "start": start, "payoff": payoff, "end": end, "score": score,
        "label": "Last-second finish", "reason": "The result appears before the reaction ends.",
    }


def verification():
    return {
        "confirmed": True,
        "setup": {"at": .1, "evidence": "The player holds position behind the barrier."},
        "action": {"at": 2, "evidence": "The player moves out and makes the final shot."},
        "payoff": {"at": 4.5, "evidence": "The results panel shows the win."},
        "visible_evidence": "The win panel appears after the final shot.",
        "speech": {"required": False},
        "label": "Last-second finish", "hook": "The final shot wins it", "score": .88,
    }


def test_quality_preview_has_audio_and_exports_original_source(tmp_path, monkeypatch):
    source = tmp_path / "recording.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=12:duration=8",
        "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=8000:duration=8",
        "-c:v", "libx264", "-c:a", "aac", "-shortest", str(source),
    ], check=True, timeout=30)
    posts = []

    def fake_post(url, *, headers, timeout, allow_redirects, **options):
        assert url == f"https://generativelanguage.googleapis.com/v1beta/models/{editor.DEFAULT_MODEL}:generateContent"
        assert headers["x-goog-api-key"] == "test-key"
        assert not allow_redirects
        assert timeout == (10, 120)
        payload = options["json"]
        video = payload["contents"][0]["parts"][0]
        assert video["inlineData"]["mimeType"] == "video/mp4"
        expected_fps = 1 if not posts else 4
        assert video["videoMetadata"]["fps"] == expected_fps
        assert payload["generationConfig"]["responseMimeType"] == "application/json"
        if not posts:
            assert payload["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
        else:
            assert "thinkingConfig" not in payload["generationConfig"]
        preview = tmp_path / "consented-preview.mp4"
        preview.write_bytes(base64.b64decode(video["inlineData"]["data"], validate=True))
        probe = subprocess.run([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,avg_frame_rate",
            "-of", "json", str(preview),
        ], check=True, capture_output=True, text=True, timeout=15)
        streams = json.loads(probe.stdout)["streams"]
        assert {stream["codec_type"] for stream in streams} == {"audio", "video"}
        encoded = next(stream for stream in streams if stream["codec_type"] == "video")
        assert encoded["avg_frame_rate"] == f"{expected_fps}/1"
        assert encoded["width"] == (480 if not posts else 720)
        expected_duration = 8 if not posts else 6.5
        assert abs(ffprobe_duration(preview) - expected_duration) <= .2
        posts.append(url)
        if len(posts) == 1:
            return response([moment(.5, 5, 7)])
        assert len(posts) == 2
        assert "Last-second finish" not in payload["contents"][0]["parts"][1]["text"]
        return model_response(verification())

    monkeypatch.setattr(editor.requests, "post", fake_post)
    clips = editor.make_quality_highlights(
        source, tmp_path / "clips", "Creator", "test-key", layout="stack",
        facecam_crop=(.1, .1, .3, .3), gameplay_crop=(.4, .1, .5, .8),
    )
    [clip] = clips
    assert len(posts) == 2
    assert clip["start"] == .5
    assert clip["title"] == "Last-second finish"
    assert 6.3 <= ffprobe_duration(Path(clip["path"])) <= 6.7
    data = json.loads((tmp_path / "clips" / "cut_list.json").read_text())
    assert data["reviewed_intervals"] == [{"start": 0.0, "duration": 8.0}]
    assert data["segments"][0]["payoff"] == 5
    assert data["segments"][0]["verification"]["action"]["at"] == 2.5
    assert data["segments"][0]["hook"] == "The final shot wins it"
    assert data["segments"][0]["score"] == .88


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


def test_live_quality_expands_short_preview_into_a_35_second_reel(tmp_path, monkeypatch):
    source = tmp_path / "two-minute-segment.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=96x54:rate=4:duration=120",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
    ], check=True, timeout=30)
    motion = [0.0] * 120
    motion[22:42] = [1.0] * 20
    motion[80:100] = [0.8] * 20
    monkeypatch.setattr(editor, "video_motion_curve", lambda *_: motion)
    uploads = []

    def fake_post(url, *, json, **options):
        part = json["contents"][0]["parts"][0]
        upload = tmp_path / f"upload-{len(uploads)}.mp4"
        upload.write_bytes(base64.b64decode(part["inlineData"]["data"], validate=True))
        uploads.append(ffprobe_duration(upload))
        if len(uploads) == 1:
            return response([moment(23, 27.5, 30)])
        assert part["videoMetadata"]["fps"] == 2
        assert "30.000 seconds" in json["contents"][0]["parts"][1]["text"]
        review = {**verification(), "clip_start": 8.5, "clip_end": 43.5}
        for name, timestamp in (("setup", 9.5), ("action", 30), ("payoff", 40.5)):
            review[name]["at"] = timestamp
        return model_response(review)

    monkeypatch.setattr(editor.requests, "post", fake_post)
    output = tmp_path / "clips"
    [clip] = editor.make_quality_highlights(source, output, "Creator", "test-key", live=True)
    assert uploads == [40, 55]
    assert clip["start"] == 66
    assert clip["length"] == 35
    assert abs(ffprobe_duration(Path(clip["path"])) - 35) <= 0.15
    cuts = json.loads((output / "cut_list.json").read_text())
    assert cuts["reviewed_intervals"] == [{"start": 22, "duration": 20}, {"start": 80, "duration": 20}]
    [segment] = cuts["segments"]
    assert segment["verification"]["setup"]["at"] == 67
    assert segment["verification"]["payoff"]["at"] == 98


@pytest.mark.parametrize(("cut_start", "cut_end"), [(5, 29), (5, 51), (18, 45)])
def test_live_quality_rejects_short_long_or_unrelated_cuts(cut_start, cut_end):
    [candidate] = editor._valid_moments(
        [moment(10, 17, 19)], [editor.PreviewInterval(52, 0, 20)], 1,
    )
    review = {**verification(), "clip_start": 5, "clip_end": 40}
    for name, timestamp in (("setup", 6), ("action", 16), ("payoff", 20)):
        review[name]["at"] = timestamp
    accepted = editor._confirmed_moment(candidate, review, 55, context_start=52)
    assert accepted["start"] == 57
    assert accepted["duration"] == 35
    assert editor._confirmed_moment(
        candidate, {**review, "clip_start": cut_start, "clip_end": cut_end}, 55, context_start=52,
    ) is None


def test_no_result_keeps_review_coverage_without_rendering(tmp_path, monkeypatch):
    preview = tmp_path / "preview.mp4"
    preview.write_bytes(b"mock MP4")
    monkeypatch.setattr(editor, "ffprobe_duration", lambda path: 35)
    monkeypatch.setattr(editor, "_make_preview",
                        lambda *_: (preview, [editor.PreviewInterval(0, 0, 35)]))
    calls = []
    monkeypatch.setattr(editor.requests, "post",
                        lambda url, **kwargs: calls.append(url) or response([]))

    def reject_render(*args, **kwargs):
        pytest.fail("An empty quality review must not create a filler clip")

    monkeypatch.setattr(editor, "render_short", reject_render)
    out = tmp_path / "clips"
    assert editor.make_quality_highlights(tmp_path / "source.mp4", out, "Creator", "test-key") == []
    data = json.loads((out / "cut_list.json").read_text())
    assert data["reviewed_intervals"] == [{"start": 0, "duration": 35}]
    assert data["segments"] == []
    assert len(calls) == 1


def test_unverified_top_moment_never_falls_back_to_unreviewed_scenes(tmp_path, monkeypatch):
    preview = tmp_path / "preview.mp4"
    preview.write_bytes(b"mock MP4")
    monkeypatch.setattr(editor, "ffprobe_duration", lambda path: 35)
    monkeypatch.setattr(editor, "_make_preview",
                        lambda *_: (preview, [editor.PreviewInterval(0, 0, 35)]))
    monkeypatch.setattr(editor, "_encode_preview",
                        lambda _, path, *args, **kwargs: path.write_bytes(b"mock MP4"))
    selected = iter([response([moment(1, 4, 8), moment(11, 14, 18, .88)]),
                     model_response({"confirmed": False})])
    monkeypatch.setattr(editor.requests, "post", lambda *args, **kwargs: next(selected))
    monkeypatch.setattr(editor, "render_short",
                        lambda *args, **kwargs: pytest.fail("Unverified clip rendered"))
    out = tmp_path / "clips"
    assert editor.make_quality_highlights(tmp_path / "source.mp4", out, "Creator", "test-key") == []
    assert json.loads((out / "cut_list.json").read_text())["segments"] == []


def test_verification_requires_grounded_beats_and_exact_speech_when_needed():
    [candidate] = editor._valid_moments(
        [{**moment(10, 14.5, 17), "requires_speech": True}],
        [editor.PreviewInterval(0, 0, 35)], 1,
    )
    review = verification()
    assert editor._confirmed_moment(candidate, review, 7) is None
    review["speech"] = {"required": True, "start": 4.4, "end": 5.2, "quote": "We did it!"}
    accepted = editor._confirmed_moment(candidate, review, 7)
    assert accepted["verification"]["speech"] == {"start": 14.4, "end": 15.2, "quote": "We did it!"}
    assert editor._confirmed_moment(candidate, {**review, "visible_evidence": ""}, 7) is None
    assert editor._confirmed_moment(candidate, {**review, "score": .4}, 7) is None
    assert editor._confirmed_moment(candidate, {**review, "payoff": {
        "at": 6.9, "evidence": "The payoff is cut off.",
    }}, 7) is None
    assert editor._confirmed_moment(candidate, {**review, "speech": {
        "required": True, "start": 4.4, "end": 8, "quote": "Out of bounds",
    }}, 7) is None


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


def test_quality_review_retries_one_timeout_then_reports_failure(tmp_path, monkeypatch):
    preview = tmp_path / "preview.mp4"
    preview.write_bytes(b"mock MP4")
    timeouts = []
    retries = []

    def slow(*args, timeout, **kwargs):
        timeouts.append(timeout)
        raise requests.ReadTimeout("do not expose key")

    monkeypatch.setattr(editor.requests, "post", slow)
    monkeypatch.setattr(editor, "_REVIEW_RETRY_DELAY", 0)
    with pytest.raises(ProcessingError, match="video review timed out") as failure:
        editor._review(preview, [editor.PreviewInterval(0, 0, 35)], "test-key",
                       editor.DEFAULT_MODEL, 1, on_retry=retries.append)
    assert timeouts == [(10, 120), (10, 45)]
    assert len(retries) == 1
    assert "do not expose key" not in str(failure.value)


@pytest.mark.parametrize("status", [403, 429])
def test_quality_review_does_not_retry_access_or_quota_errors(tmp_path, monkeypatch, status):
    preview = tmp_path / "preview.mp4"
    preview.write_bytes(b"mock MP4")
    calls = []

    def denied(*args, **kwargs):
        calls.append(status)
        return SimpleNamespace(status_code=status)

    monkeypatch.setattr(editor.requests, "post", denied)
    models = editor.GeminiReviewModels(editor.DEFAULT_MODEL, editor.DEFAULT_FALLBACK_MODEL)
    with pytest.raises(ProcessingError):
        editor._review(preview, [editor.PreviewInterval(0, 0, 35)], "test-key", models, 1)
    assert calls == [status]


def test_gemini_rechecks_primary_after_using_backup(tmp_path, monkeypatch):
    preview = tmp_path / "preview.mp4"
    preview.write_bytes(b"mock MP4")
    calls = []
    now = 100.0
    monkeypatch.setattr(editor, "time", SimpleNamespace(monotonic=lambda: now, sleep=lambda _: None))
    models = editor.GeminiReviewModels(editor.DEFAULT_MODEL, editor.DEFAULT_FALLBACK_MODEL)

    def review(url, *, json, **kwargs):
        model = url.rsplit("/", 1)[-1].removesuffix(":generateContent")
        calls.append(model)
        if model == editor.DEFAULT_FALLBACK_MODEL:
            assert "thinkingConfig" not in json["generationConfig"]
        if len(calls) == 1:
            return SimpleNamespace(status_code=503)
        return response([])

    monkeypatch.setattr(editor.requests, "post", review)
    interval = [editor.PreviewInterval(0, 0, 10)]
    assert editor._review(preview, interval, "test-key", models, 1) == []
    assert editor._review(preview, interval, "test-key", models, 1) == []
    now += 301
    assert editor._review(preview, interval, "test-key", models, 1) == []
    assert calls == [models.primary, models.fallback, models.fallback, models.primary]


def test_quality_review_rechecks_permission_before_resending(tmp_path, monkeypatch):
    preview = tmp_path / "preview.mp4"
    preview.write_bytes(b"mock MP4")
    calls = []
    permitted = True

    def busy(*args, **kwargs):
        calls.append(503)
        return SimpleNamespace(status_code=503)

    def revoke_permission(message):
        nonlocal permitted
        permitted = False

    def check_active():
        if not permitted:
            raise ProcessingError("Review disabled.")

    monkeypatch.setattr(editor.requests, "post", busy)
    monkeypatch.setattr(editor, "_REVIEW_RETRY_DELAY", 0)
    with pytest.raises(ProcessingError, match="Review disabled"):
        editor._review(preview, [editor.PreviewInterval(0, 0, 35)], "test-key",
                       editor.DEFAULT_MODEL, 1, check_active=check_active, on_retry=revoke_permission)
    assert calls == [503]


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
