import json
import os
import subprocess
from pathlib import Path

import numpy as np
import pytest

from engine import ProcessingError, energy_curve, ffprobe_duration, make_highlights, render_short


CAMERA = (.7, 0, .3, .4)
GAMEPLAY = (0, 0, .35, 1)


@pytest.fixture
def recording(tmp_path):
    source = tmp_path / "recording.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "color=blue:s=320x180:d=2:r=15,"
        "drawbox=x=0:y=0:w=112:h=180:c=red:t=fill,"
        "drawbox=x=224:y=0:w=96:h=72:c=lime:t=fill",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
    ], check=True, timeout=30)
    return source


def first_frame(video):
    pixels = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(video), "-frames:v", "1", "-c:v", "rawvideo",
        "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
    ], timeout=30)
    return np.frombuffer(pixels, dtype=np.uint8).reshape(1280, 720, 3)


def test_stack_frame_uses_separate_crops_without_legacy_branding(recording, tmp_path):
    destination = tmp_path / "stack.mp4"
    render_short(recording, destination, 0, 1, creator="CREATOR NAME", headline="LEGACY TITLE",
                 layout="stack", facecam_crop=CAMERA, gameplay_crop=GAMEPLAY)
    frame = first_frame(destination)
    for y in (4, 80, 270, 536):
        assert frame[y, 52].tolist() == pytest.approx([0, 255, 0], abs=12)
    for y in (545, 750, 1100, 1270):
        assert frame[y, 52].tolist() == pytest.approx([255, 0, 0], abs=12)

    center_game = tmp_path / "center-game.mp4"
    render_short(recording, center_game, 0, 1, layout="stack", facecam_crop=CAMERA)
    assert first_frame(center_game)[900, 360].tolist() == pytest.approx([0, 0, 255], abs=12)


def test_overlay_rounds_camera_and_shows_only_the_optional_hook(recording, tmp_path):
    plain = tmp_path / "overlay.mp4"
    options = {"layout": "overlay", "facecam_crop": CAMERA, "gameplay_crop": GAMEPLAY}
    render_short(recording, plain, 0, 1, **options)
    frame = first_frame(plain)
    assert frame[190, 540].tolist() == pytest.approx([0, 255, 0], abs=12)
    assert frame[97, 400].tolist() == pytest.approx(frame[90, 380].tolist(), abs=14)
    assert frame[750, 360].tolist() == pytest.approx([255, 0, 0], abs=12)
    assert 35 < frame[90, 380, 0] < 220
    assert (frame[306:394].min(axis=2) > 200).sum() == 0

    labeled = tmp_path / "overlay-with-hook.mp4"
    render_short(recording, labeled, 0, 1, hook="Thirty seconds left", **options)
    assert (first_frame(labeled)[306:394].min(axis=2) > 200).sum() > 100


@pytest.mark.parametrize(("layout", "offsets", "camera_pixel", "game_pixel", "old_camera_pixel"), [
    ("stack", {"facecam": (.25, .125), "gameplay": (-.125, -.125)}, (450, 360), (880, 350), (50, 360)),
    ("overlay", {"facecam": (-.45, .15), "gameplay": (.15, .1)}, (380, 200), (1000, 450), (185, 540)),
])
def test_render_uses_independent_panel_positions(recording, tmp_path, layout, offsets,
                                                 camera_pixel, game_pixel, old_camera_pixel):
    destination = tmp_path / "moved.mp4"
    render_short(recording, destination, 0, 1, layout=layout, facecam_crop=CAMERA,
                 gameplay_crop=GAMEPLAY, panel_offsets=offsets)
    frame = first_frame(destination)
    assert frame[camera_pixel].tolist() == pytest.approx([0, 255, 0], abs=12)
    assert frame[game_pixel].tolist() == pytest.approx([255, 0, 0], abs=12)
    assert frame[old_camera_pixel][1] < 150


def test_video_without_audio_exports_with_classic_highlights(recording, tmp_path):
    assert energy_curve(recording) == []
    [clip] = make_highlights(recording, tmp_path / "clips", "Test source", count=1,
                             layout="stack", facecam_crop=CAMERA)
    assert clip["score"] == 0
    assert ffprobe_duration(Path(clip["path"])) == pytest.approx(2, abs=.1)


def test_corrupt_audio_track_reports_decode_error(recording, tmp_path):
    source = tmp_path / "with-audio.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(recording), "-f", "lavfi", "-i",
        "sine=440:sample_rate=16000:duration=2", "-c:v", "copy", "-c:a", "aac", str(source),
    ], check=True, timeout=30)
    assert max(energy_curve(source)) > 0.01
    packets = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "a", "-show_packets",
        "-show_entries", "packet=pos,size", "-of", "json", str(source),
    ], timeout=30))["packets"]
    damaged = bytearray(source.read_bytes())
    for packet in packets:
        start, size = int(packet["pos"]), int(packet["size"])
        damaged[start:start + size] = b"\xff" * size
    source.write_bytes(damaged)
    with pytest.raises(ProcessingError, match="could not decode audio"):
        energy_curve(source)


def test_reel_layout_requires_valid_facecam_and_gameplay_crops(recording, tmp_path):
    destination = tmp_path / "invalid.mp4"
    with pytest.raises(ValueError, match="facecam crop"):
        render_short(recording, destination, 0, 1, layout="stack")
    with pytest.raises(ValueError, match="gameplay crop"):
        render_short(recording, destination, 0, 1, layout="overlay", facecam_crop=CAMERA,
                     gameplay_crop=(.8, 0, .3, 1))
    with pytest.raises(ValueError, match="positions"):
        render_short(recording, destination, 0, 1, layout="stack", facecam_crop=CAMERA,
                     panel_offsets={"facecam": [0, 2]})
    assert not destination.exists()


@pytest.mark.parametrize(("status", "reason"), [
    (255, r"exited with code 255"),
    pytest.param(-9, r"terminated by signal 9 \(SIGKILL\)",
                 marks=pytest.mark.skipif(os.name != "posix", reason="POSIX signal status")),
])
def test_render_error_without_stderr_reports_exit_reason(tmp_path, monkeypatch, status, reason):
    def failed_render(args, **kwargs):
        Path(args[-1]).write_bytes(b"partial clip")
        return subprocess.CompletedProcess(args, status)

    monkeypatch.setattr(subprocess, "run", failed_render)
    destination = tmp_path / "existing.mp4"
    destination.write_bytes(b"prior clip")
    with pytest.raises(ProcessingError, match=reason) as error:
        render_short(tmp_path / "source.mp4", destination, 0, 1)
    assert "FFmpeg provided no diagnostic output" in str(error.value)
    assert destination.read_bytes() == b"prior clip"
    assert list(tmp_path.iterdir()) == [destination]


def test_render_error_keeps_bounded_stderr_tail(tmp_path, monkeypatch):
    def failed_render(args, *, stderr, **kwargs):
        stderr.write(b"discard this message\n" + b"x" * 5000 + b"\nNo space left on device.\xff\n")
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(subprocess, "run", failed_render)
    with pytest.raises(ProcessingError, match="exited with code 1") as error:
        render_short(tmp_path / "source.mp4", tmp_path / "clip.mp4", 0, 1)
    message = str(error.value)
    assert "No space left on device" in message
    assert "discard this message" not in message
    assert len(message) < 350


def test_render_timeout_reports_limit_and_last_stderr(tmp_path, monkeypatch):
    def timed_out(args, *, stderr, timeout, **kwargs):
        stderr.write(b"Slow input\n")
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(subprocess, "run", timed_out)
    with pytest.raises(ProcessingError, match=r"FFmpeg timed out after \d+ seconds\. Slow input"):
        render_short(tmp_path / "source.mp4", tmp_path / "clip.mp4", 0, 1)
