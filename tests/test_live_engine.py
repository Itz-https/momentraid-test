"""Verify live segment dispatch and source timestamps without platform access."""
import json
import subprocess
import threading

import montage
from engine import ffprobe_duration
from live_engine import closed_segments, render_live_segment, watch_closed_segments


def generate_segment(folder, index, seconds=3):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"part_{index:04d}.mkv"
    subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=12:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=8000:duration={seconds}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], check=True, timeout=25)
    return path


def test_only_closed_segments_are_dispatched(tmp_path):
    parts = [generate_segment(tmp_path, index) for index in range(3)]
    assert closed_segments(tmp_path, finished=False) == parts[:2]
    finished = threading.Event()
    first_two = threading.Event()
    seen = []

    def on_segment(path, index, offset):
        seen.append((path, index, offset))
        if index == 1:
            first_two.set()

    worker = threading.Thread(
        target=watch_closed_segments, args=(tmp_path, finished, on_segment),
        kwargs={"interval": 0.02}, daemon=True,
    )
    worker.start()
    try:
        assert first_two.wait(timeout=5)
        assert [item[0] for item in seen] == parts[:2]
    finally:
        finished.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert [item[0] for item in seen] == parts
    assert [item[1] for item in seen] == [0, 1, 2]
    assert seen[0][2] == 0.0
    assert seen[1][2] == ffprobe_duration(parts[0])
    assert seen[2][2] == sum(ffprobe_duration(part) for part in parts[:2])


def test_newly_opened_empty_segment_makes_previous_one_available(tmp_path):
    part = generate_segment(tmp_path, 0)
    (tmp_path / "part_0001.mkv").touch()
    finished = threading.Event()
    published = threading.Event()
    seen = []

    def on_segment(path, index, offset):
        seen.append((path, index, offset))
        published.set()

    worker = threading.Thread(
        target=watch_closed_segments, args=(tmp_path, finished, on_segment),
        kwargs={"interval": 0.02}, daemon=True,
    )
    worker.start()
    try:
        assert published.wait(timeout=5), "First segment was not dispatched during capture"
    finally:
        finished.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert seen == [(part, 0, 0.0)]


def test_failed_segment_render_keeps_offset_for_next_segment(tmp_path):
    parts = [generate_segment(tmp_path, index) for index in range(2)]
    finished = threading.Event()
    finished.set()
    seen = []
    errors = []

    def on_segment(path, index, offset):
        if index == 0:
            raise ValueError("Test render failure")
        seen.append((path, index, offset))

    stats = watch_closed_segments(tmp_path, finished, on_segment, on_error=errors.append)
    assert stats == {"processed_segments": 1, "failed_segments": 1}
    assert seen == [(parts[1], 1, ffprobe_duration(parts[0]))]
    assert errors == ["Segment 1: ValueError: Test render failure"]


def test_short_final_segment_has_one_motion_score_per_second():
    motion = [0.1, 0.8, 0.2]
    scores = montage.score_timeline([0.1, 0.2, 0.1], motion, 3)
    assert len(scores) == 3
    assert scores[1] > scores[0]


def test_live_segment_publishes_stream_times(tmp_path, monkeypatch):
    source = generate_segment(tmp_path / "recordings", 4, seconds=4)
    emitted = []
    crop = (.3, .2, .15, .5)

    def fake_montage(path, folder, creator, **kwargs):
        assert path == source
        assert kwargs["layout"] == "split"
        assert kwargs["facecam_crop"] == crop
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cut_list.json").write_text(
            json.dumps({"segments": [{"start": 1.5, "duration": 2}]}), encoding="utf-8"
        )
        return [{"path": str(folder / "highlight_montage.mp4"),
                 "start": 1.5, "length": 2, "score": 0.7}]

    monkeypatch.setattr(montage, "make_montage", fake_montage)
    render_live_segment(source, 4, 900, tmp_path / "clips", "OWNER",
                        layout="split", facecam_crop=crop, on_clip=emitted.append)
    assert len(emitted) == 1
    assert emitted[0]["start"] == 901.5
    data = json.loads((tmp_path / "clips" / "live_0004" / "cut_list.json").read_text())
    assert data["segments"][0]["stream_start"] == 901.5
