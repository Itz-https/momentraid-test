"""MomentRaid candidate-first video AI analysis for long source recordings.

The cheap scan operates locally; ONLY chosen excerpts are sent to Gemini after
explicit AI consent. Candidate ranking is heuristic, not a claim to understand
an ace. Long recordings remain subject to upload size and CPU limits.
"""
from __future__ import annotations

import json
import math
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from engine import ProcessingError, energy_curve, ffprobe_duration

# One compact Gemini request instead of an API request for each long segment.
SOURCE_LIMIT = 8 * 3600
WINDOW_LENGTH = 130.0  # Includes more context than the old eight-second crops.
MAX_WINDOWS = 3  # <= 6.5 min of AI input, rather than several hours.
PREVIEW_W, PREVIEW_H, PREVIEW_FPS = 854, 480, 8
GAP_SECONDS = 2.0  # Black slate prevents treating unrelated excerpts as one event.


def _run(cmd: list[str], timeout: float, message: str) -> None:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProcessingError(f"{message}: FFmpeg timed out") from exc
    if result.returncode:
        raise ProcessingError(f"{message}: {result.stderr[-400:]}")


def coarse_motion(source: Path, duration: float) -> list[float]:
    """Read low-resolution keyframes rather than fully decoding gameplay frames.

    Returns approximate per-second motion; speed/accuracy depend on keyframe
    placement. If this optional scan fails, audio ranking is still possible.
    """
    frame_size = 96 * 54
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error",
           "-skip_frame", "nokey", "-i", str(source), "-an",
           "-vf", "fps=1/4,scale=96:54:flags=fast_bilinear,format=gray",
           "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    try:
        output = subprocess.run(cmd, capture_output=True, timeout=140)
        if output.returncode:
            return []
        count = min(len(output.stdout) // frame_size, math.ceil(duration / 4) + 2)
        if count < 2:
            return []
        frames = np.frombuffer(output.stdout[:count*frame_size], dtype=np.uint8)
        frames = frames.reshape(count, 54, 96).astype(np.int16)
        delta = np.abs(np.diff(frames, axis=0)).mean(axis=(1, 2))
        # Distribute coarse keyframe motion over the sampled four-second period.
        return np.repeat(np.r_[0, delta], 4)[:math.ceil(duration)].astype(float).tolist()
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []


def _normalize_rare_peaks(samples: np.ndarray) -> np.ndarray:
    """Preserve short exciting spikes even if <5% of a long recording.

    The older p95 normalizer drops a 5-second ace in a two-hour video entirely.
    """
    samples = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)
    low = float(np.percentile(samples, 20))
    high = float(np.percentile(samples, 99.5))
    if high - low < 1e-5:
        high = float(np.max(samples))
    if high - low < 1e-5:
        return np.zeros_like(samples)
    return np.clip((samples-low)/(high-low), 0, 1)


def candidate_scores(audio: list[float], motion: list[float], duration: float) -> np.ndarray:
    """General audio/motion signals; no game-specific kill detection or OCR."""
    n = max(1, math.ceil(duration))
    a = np.zeros(n, dtype=np.float64)
    m = np.zeros(n, dtype=np.float64)
    a[:min(n, len(audio))] = audio[:n]
    m[:min(n, len(motion))] = motion[:n]
    loud = _normalize_rare_peaks(np.log1p(np.maximum(0,a)*70))
    movement = _normalize_rare_peaks(np.maximum(0,m))
    burst = _normalize_rare_peaks(np.maximum(0, np.diff(loud, prepend=loud[0])))
    if loud.max() < .001:
        return .8*movement + .2*_normalize_rare_peaks(np.abs(np.diff(movement,prepend=movement[0])))
    if movement.max() < .001:
        return .8*loud + .2*burst
    return .45*loud + .4*movement + .15*burst


def choose_candidate_windows(audio: list[float], motion: list[float],
                             duration: float, *, count: int = MAX_WINDOWS,
                             length: float = WINDOW_LENGTH) -> list[dict]:
    """Choose activity-based excerpts across the recording with aftermath time.

    Selection cannot guarantee an ace will be found: loud menus and quiet
    moments can confuse this stage. Windows deliberately extend after a peak.
    """
    if not math.isfinite(duration) or duration < 3 or count < 1:
        return []
    length = min(duration, max(20.0, float(length)))
    count = min(int(count), max(1, math.ceil(duration / (length * 1.1))))
    scores = candidate_scores(audio, motion, duration)
    if scores.size == 0:
        return [{"start": 0.0, "duration": round(length, 2), "rank": 0.0}]
    # Sustained action matters more than a single noisy second.
    smooth = np.convolve(scores, np.ones(18)/18, mode="same")
    active = scores * .35 + smooth * .65
    n = len(active)
    if float(active.max()) < 0.005:
        anchors = np.linspace(length*.35, max(length*.35, duration-length*.6), count)
        priority = [(float(t), 0.0) for t in anchors]
    else:
        step = 5 if duration < 3600 else 12
        priority = [(float(t), float(active[min(n-1,int(t))]))
                    for t in range(0, int(duration), step)]
        priority.sort(key=lambda v:v[1], reverse=True)
    chosen = []
    covered_buckets = set()
    # For hour-long footage, look across the full timeline instead of letting
    # three noisy scenes from one minute consume the entire AI budget.
    spread_across_time = duration >= 1800 and count > 1
    max_start = max(0.0, duration - length)
    for t, activity in priority:
        bucket = min(count - 1, int(t / max(1.0, duration / count)))
        if spread_across_time and bucket in covered_buckets:
            continue
        # Allow approx 65% of window AFTER candidate: final kill can be later.
        start = min(max_start, max(0.0, t - length*.35))
        end = start + length
        if any(max(start, item["start"]) < min(end, item["start"] + item["duration"] + 10)
               for item in chosen):
            continue
        chosen.append({"start":round(start,2), "duration":round(length,2),
                       "rank":round(activity,3)})
        covered_buckets.add(bucket)
        if len(chosen) >= count:
            break
    if not chosen:
        chosen = [{"start": 0.0, "duration":round(length,2), "rank":0.0}]
    return sorted(chosen, key=lambda d:d["start"])


def _has_audio(source: Path) -> bool:
    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0",
                             "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(source)],
                            capture_output=True, text=True, timeout=30)
    return result.returncode == 0 and "audio" in result.stdout


def _transcode_segment(source: Path, target: Path, start: float,
                       duration: float, has_audio: bool) -> None:
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
           "-ss", str(start), "-i", str(source), "-t", str(duration),
           "-map", "0:v:0"]
    if has_audio:
        cmd += ["-map", "0:a:0"]
    cmd += ["-vf", f"scale={PREVIEW_W}:{PREVIEW_H}:force_original_aspect_ratio=decrease,"
            f"pad={PREVIEW_W}:{PREVIEW_H}:(ow-iw)/2:(oh-ih)/2,fps={PREVIEW_FPS},format=yuv420p",
            "-r", str(PREVIEW_FPS), "-c:v", "libx264", "-preset", "ultrafast",
            "-crf", "32", "-maxrate", "700k", "-bufsize", "1400k"]
    if has_audio:
        cmd += ["-c:a", "aac", "-ar", "16000", "-ac", "1", "-b:a", "48k"]
    cmd += ["-movflags", "+faststart", str(target)]
    _run(cmd, 180, "Could not build compact AI preview")


def _gap(target: Path, has_audio: bool) -> None:
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y",
           "-f", "lavfi", "-i", f"color=c=black:s={PREVIEW_W}x{PREVIEW_H}:r={PREVIEW_FPS}"]
    if has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono"]
    cmd += ["-t", str(GAP_SECONDS), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32"]
    if has_audio:
        cmd += ["-c:a", "aac", "-ar", "16000", "-ac", "1", "-b:a", "48k"]
    cmd += [str(target)]
    _run(cmd, 30, "Could not create separator")


def build_preview(source: Path, windows: list[dict], directory: Path) -> tuple[Path,list[dict]]:
    """Generate a compressed, time-mapped AI preview from local source excerpts."""
    if not windows:
        raise ProcessingError("No candidate windows")
    directory.mkdir(parents=True, exist_ok=True)
    audio = _has_audio(source)
    paths = []
    mapping = []
    offset = 0.0
    for i, window in enumerate(windows):
        if i:
            blank = directory / f"separator_{i:02d}.mp4"
            _gap(blank, audio)
            paths.append(blank)
            offset += ffprobe_duration(blank)
        part = directory / f"sample_{i:02d}.mp4"
        _transcode_segment(source, part, window["start"], window["duration"], audio)
        actual = ffprobe_duration(part)
        if actual < 3:
            raise ProcessingError("AI candidate excerpt is too short")
        paths.append(part)
        mapping.append({"source_start":window["start"], "preview_start":round(offset,3),
                        "preview_end":round(offset+actual,3),"source_duration":actual,
                        "rank":window.get("rank",0)})
        offset += actual
    listing = directory / "preview_parts.txt"
    listing.write_text("".join(f"file '{p.name}'\n" for p in paths), encoding="utf-8")
    preview = directory / "ai_preview.mp4"
    _run(["ffmpeg","-nostdin","-hide_banner","-v","error","-y", "-f","concat",
          "-safe","0","-i",str(listing),"-c","copy","-movflags","+faststart",
          str(preview)],60,"Could not join AI preview excerpts")
    return preview, mapping


def remap_events(picks: list[dict], mapping: list[dict], duration: float,
                 *, max_events: int=4) -> list[dict]:
    """Map preview-local event boundaries to source; reject cross-excerpt cuts."""
    events=[]
    for event in picks:
        start = float(event["start"])
        climax = float(event["climax"])
        payoff = float(event["payoff_end"])
        end = start + float(event["duration"])
        if not all(math.isfinite(x) for x in (start,climax,payoff,end)):
            continue
        for excerpt in mapping:
            a,b = excerpt["preview_start"], excerpt["preview_end"]
            # Do not accept an event that would end before the actual payoff
            # or straddle an inserted slate/discontinuous source segment.
            if not (a <= start < climax < payoff < b-0.5 and end <= b+0.1):
                continue
            offset = excerpt["source_start"] - a
            candidate = dict(event)
            candidate["start"] = round(max(0,start+offset),2)
            candidate["duration"] = round(min(duration,end+offset)-candidate["start"],2)
            candidate["climax"] = round(climax+offset,2)
            candidate["payoff_end"] = round(payoff+offset,2)
            candidate["reason"] = str(event.get("reason","Completed highlight"))[:220]
            if candidate["duration"] > 3:
                events.append(candidate)
            break
    if not events:
        raise ProcessingError("AI did not find a complete event inside the selected excerpts. Try a different/shorter source video.")
    # Deduplicate segments from overlapping source areas, preserve complete arcs.
    events.sort(key=lambda e:e["score"],reverse=True)
    chosen=[]
    runtime=0.0
    for candidate in events:
        st=candidate["start"]
        en=st+candidate["duration"]
        if runtime+candidate["duration"] > 179:
            continue
        if any(max(st,x["start"]) < min(en,x["start"]+x["duration"]) for x in chosen):
            continue
        chosen.append(candidate)
        runtime+=candidate["duration"]
        if len(chosen)>=max_events:
            break
    if not chosen:
        raise ProcessingError("No complete events fit in the final Short")
    return sorted(chosen,key=lambda x:x["start"])


def analyze_long_video(source: Path, duration: float, key: str,
                       *, analyzer, on_progress=None) -> list[dict]:
    """Scan locally, ask AI to inspect only compact excerpts, map results back."""
    if duration > SOURCE_LIMIT:
        raise ProcessingError("This prototype supports up to 8-hour source files; split longer footage")
    if on_progress:
        on_progress("scanning")
    try:
        audio = energy_curve(source)
    except ProcessingError:
        audio = []  # Silent source: use motion ranking instead.
    motion = coarse_motion(source, duration)
    windows = choose_candidate_windows(audio,motion,duration)
    with tempfile.TemporaryDirectory(prefix="momentraid-ai-preview-") as scratch:
        preview,mapping=build_preview(source,windows,Path(scratch))
        if on_progress:
            on_progress("analyzing")
        picks=analyzer(preview,ffprobe_duration(preview),key)
        return remap_events(picks,mapping,duration)