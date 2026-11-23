"""Automatic highlight montage for MomentRaid.

Free local multi-signal heuristic: audio peaks, visible motion and scene changes.
It CANNOT understand gameplay story, funny dialogue or recognize GTA events.
Selects multiple disjoint segments, joins them into a single edited Short, and
writes a JSON cut list so every selected moment can be reviewed later.
"""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from engine import (FacecamCrop, PanelOffsets, ProcessingError, energy_curve, ffprobe_duration, render_short,
                    validate_facecam_crop, validate_gameplay_crop)


def _probe_dimensions(video: Path) -> tuple[int, int]:
    res = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height", "-of", "csv=p=0",
                          str(video)], capture_output=True, text=True, timeout=30)
    if res.returncode or not res.stdout.strip():
        raise ProcessingError("Could not read video dimensions")
    try:
        return tuple(map(int, res.stdout.splitlines()[0].split(",")[:2]))
    except (ValueError, IndexError) as exc:
        raise ProcessingError("Invalid video dimensions") from exc


def video_motion_curve(video: Path, duration: float) -> list[float]:
    """Stream frames at one per second; bounded memory even for long videos.

    The output is a raw visual-change estimate per sampled second. It does not
    require OpenCV, a GPU, external services, or any model downloads.
    """
    w, h = 128, 72
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(video),
           "-an", "-vf", f"fps=1,scale={w}:{h}:flags=fast_bilinear,format=gray",
           "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    values: list[float] = []
    previous = None
    try:
        # Two hours maximum analyzed in one job to avoid unbounded CPU use.
        for _ in range(min(math.ceil(duration), 7200)):
            data = proc.stdout.read(w * h)
            if len(data) != w * h:
                break
            frame = np.frombuffer(data, dtype=np.uint8).astype(np.float32).reshape(h, w)
            if previous is None:
                values.append(0.0)
            else:
                delta = np.abs(frame - previous)
                # Give the middle 70% a little extra weight; gameplay usually sits there.
                middle = delta[:, int(w * .15):int(w * .85)]
                activity = 0.55 * float(middle.mean()) + 0.45 * float(delta.mean())
                values.append(activity)
            previous = frame
    finally:
        proc.stdout.close()
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if not values:
        raise ProcessingError("Video analysis couldn't decode any frames")
    return values


def _normalize(values: np.ndarray) -> np.ndarray:
    values = np.nan_to_num(values, nan=0.0, posinf=0.0, neginf=0.0)
    low, high = np.percentile(values, [15, 95])
    if high - low < 1e-5:
        return np.zeros_like(values)
    return np.clip((values - low) / (high - low), 0, 1)


def score_timeline(audio: list[float], motion: list[float], duration: float) -> list[float]:
    """Return second-by-second scores (0..1) for important *candidate* moments."""
    n = max(1, math.ceil(duration))
    a = np.zeros(n, dtype=np.float64)
    v = np.zeros(n, dtype=np.float64)
    for output, samples in ((a, audio), (v, motion)):
        c = min(n, len(samples))
        output[:c] = samples[:c]
    # RMS sound levels are logarithmic perceptually; log improves detection.
    loud = _normalize(np.log1p(a * 70))
    movement = _normalize(v)
    # Visual scene-change spikes matter, but aren't sufficient evidence on their own.
    average = np.convolve(np.pad(v, (2, 2)), np.ones(5) / 5, mode="valid")
    jumps = _normalize(np.maximum(0, v - average))
    if np.max(loud) < 0.01:
        combined = 0.77 * movement + 0.23 * jumps
    elif np.max(movement) < 0.01:
        combined = loud
    else:
        combined = 0.43 * loud + 0.45 * movement + 0.12 * jumps
    # Neighboring seconds provide context, avoiding a cut on an isolated loud frame.
    combined = np.convolve(np.pad(combined, (1, 1)), np.array([.15, .7, .15]), mode="valid")
    return combined.clip(0, 1).tolist()


def select_montage_segments(scores: list[float], duration: float, *, max_segments: int = 5,
                            target_length: float | None = None) -> list[dict]:
    """Pick short, disjoint high-scoring segments; strongest one plays first."""
    if duration < 3 or not math.isfinite(duration) or max_segments < 1:
        return []
    if target_length is None:
        target_length = 5.5 if duration < 40 else (7.0 if duration < 150 else 8.0)
    length = min(max(3.0, target_length), duration)
    count = min(max_segments, max(1, int(duration / (length + 2))))
    if duration < 2 * length + 2:
        count = 1
    timeline = np.asarray(scores, dtype=np.float64)
    timeline = np.nan_to_num(timeline, nan=0.0, posinf=0.0, neginf=0.0)
    if len(timeline) == 0:
        timeline = np.zeros(max(1, math.ceil(duration)))
    candidates = []
    step = 1.0 if duration <= 600 else 2.0
    for start in np.arange(0, max(0.01, duration - length) + 0.01, step):
        begin = int(start)
        end = max(begin + 1, math.ceil(start + length))
        window = timeline[begin:min(len(timeline), end)]
        if not len(window):
            continue
        score = 0.65 * float(window.mean()) + 0.35 * float(np.percentile(window, 85))
        candidates.append((float(start), score))
    if not candidates:
        candidates = [(0.0, 0.0)]
    selected=[]
    for start, score in sorted(candidates, key=lambda p:(-p[1], p[0])):
        if any(max(start, old["start"]) < min(start + length, old["start"] + old["duration"] + 1.0)
               for old in selected):
            continue
        selected.append({"start": round(start, 2), "duration": round(length, 2),
                         "score": round(score, 3)})
        if len(selected) >= count:
            break
    # Hook with strongest moment, then order remaining moments in stream order.
    return selected[:1] + sorted(selected[1:], key=lambda x:x["start"])


def make_montage(source: Path, output_dir: Path, creator: str,
                 *, layout: str = "auto", focus: float = 50,
                 headline: str = "BEST GAMING MOMENTS",
                 on_clip=None, facecam: str = "top-left",
                 facecam_crop: FacecamCrop | None = None, gameplay_crop: FacecamCrop | None = None,
                 hook: str = "", panel_offsets: PanelOffsets | None = None) -> list[dict]:
    """Analyze a video and produce ONE multi-cut edited Short plus JSON timestamps.

    The existing clip-library callback receives one standard clip dictionary.
    """
    facecam_crop = validate_facecam_crop(facecam_crop)
    gameplay_crop = validate_gameplay_crop(gameplay_crop)
    duration = ffprobe_duration(source)
    if duration < 3:
        raise ProcessingError("Need at least 3 seconds of footage for a montage")
    audio = energy_curve(source)
    motion = video_motion_curve(source, duration)
    scores = score_timeline(audio, motion, duration)
    picks = select_montage_segments(scores, duration)
    if not picks:
        raise ProcessingError("No candidate moments found")
    output_dir.mkdir(parents=True, exist_ok=True)
    output = (output_dir / "highlight_montage.mp4").resolve()
    with tempfile.TemporaryDirectory(prefix="momentraid-cuts-") as scratch:
        tmp = Path(scratch)
        segments=[]
        for i, shot in enumerate(picks):
            dest=tmp / f"cut_{i:02d}.mp4"
            label = headline if i == 0 else f"MOMENT {i + 1} / {len(picks)}"
            reel_options = {"gameplay_crop": gameplay_crop} if gameplay_crop is not None else {}
            if panel_offsets is not None:
                reel_options["panel_offsets"] = panel_offsets
            if hook and i == 0:
                reel_options["hook"] = hook
            render_short(source, dest, shot["start"], shot["duration"], creator,
                         label, layout=layout, focus=focus, facecam=facecam,
                         facecam_crop=facecam_crop, **reel_options)
            segments.append(dest)
        # All clips share encoder, dimensions and audio properties because each
        # is rendered using the same function. Stream-copy concat saves CPU.
        listing = tmp / "cuts.txt"
        listing.write_text("".join(f"file '{p.name}'\n" for p in segments))
        command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                   "-f", "concat", "-safe", "0", "-i", str(listing),
                   "-c", "copy", "-movflags", "+faststart", str(output)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=120,
                                cwd=tmp)
        if result.returncode or not output.exists() or output.stat().st_size < 1000:
            output.unlink(missing_ok=True)
            raise ProcessingError("Could not join selected highlights: " + result.stderr[-500:])
    timeline = {
        "type": "montage", "method": "audio and motion activity",
        "source_duration": round(duration, 2), "segments": picks,
        "output_duration": round(sum(s["duration"] for s in picks), 2),
    }
    (output_dir / "cut_list.json").write_text(json.dumps(timeline, indent=2))
    clip = {"name": output.name, "path": str(output), "start": picks[0]["start"],
            "length": round(sum(s["duration"] for s in picks), 2),
            "score": round(float(np.mean([s["score"] for s in picks])), 3)}
    if on_clip:
        on_clip(clip)
    return [clip]
