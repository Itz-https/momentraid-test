from pathlib import Path
import subprocess

from engine import choose_highlights, ffprobe_duration, make_highlights
from app import parse_creator


def test_creator_parser():
    assert parse_creator("youtube", "https://youtube.com/@Game_Channel/live") == "@Game_Channel"
    assert parse_creator("twitch", "https://www.twitch.tv/SampleCreator") == "samplecreator"
    assert parse_creator("youtube", "UC" + "x" * 22) == "UC" + "x" * 22


def test_audio_scoring():
    energy = [.02] * 100 + [.7] * 25 + [.02] * 60 + [.9] * 25 + [.02] * 30
    result = choose_highlights(energy, 240, count=2)
    assert len(result) == 2
    assert abs(result[0][0] - result[1][0]) > 20
    assert result[0][2] > 0


def test_silent_fallback():
    result = choose_highlights([0.0]*75, 75, count=2)
    assert len(result) == 2


def test_video_render(tmp_path):
    sample = tmp_path / "sample.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=320x180:rate=15:duration=8", "-f", "lavfi",
        "-i", "sine=frequency=600:sample_rate=8000:duration=8", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(sample)],
        check=True, timeout=40)
    results = make_highlights(sample, tmp_path / "out", "TEST STREAM", count=1)
    assert len(results) == 1
    clip = Path(results[0]["path"])
    assert clip.exists() and clip.stat().st_size > 10_000
    assert ffprobe_duration(clip) > 1