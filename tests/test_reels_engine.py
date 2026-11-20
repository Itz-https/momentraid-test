import json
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
    assert not destination.exists()
