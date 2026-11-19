"""MomentRaid Live: local highlight selection and vertical-video rendering.

This is a volume/contrast based highlight estimator, NOT semantic AI.
An optional local Whisper model can add subtitles when installed.
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from auto_focus import auto_focus


class ProcessingError(RuntimeError):
    pass


def ffprobe_duration(path: Path) -> float:
    result = subprocess.run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ], capture_output=True, text=True, timeout=45)
    if result.returncode:
        raise ProcessingError("ffprobe could not read the video: " + result.stderr[-350:])
    try:
        duration = float(result.stdout.strip())
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("invalid duration")
        return duration
    except ValueError as exc:
        raise ProcessingError("Video duration unavailable") from exc


def energy_curve(path: Path) -> list[float]:
    """Decode one-second PCM blocks; memory stays low even for multi-hour streams."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
           "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    result = []
    blocksize = 8000 * 2
    try:
        while True:
            data = proc.stdout.read(blocksize)
            if not data:
                break
            pcm = np.frombuffer(data[:len(data) // 2 * 2], dtype="<i2").astype(np.float32)
            if pcm.size:
                result.append(float(np.sqrt(np.mean((pcm / 32768.0) ** 2))))
    finally:
        proc.stdout.close()
        rc = proc.wait(timeout=30)
    if rc != 0:
        raise ProcessingError("FFmpeg could not decode audio from the recording")
    return result


def choose_highlights(energy: list[float], duration: float, count: int = 5,
                      length: int = 32) -> list[tuple[float, float, float]]:
    """Rank energetic audio moments, keeping brief peaks and context around them.

    This is a heuristic: it has NO understanding of gameplay or speech meaning.
    """
    if duration <= 0 or count < 1:
        return []
    clip_length = min(float(length), duration)
    max_start = max(duration - clip_length, 0.0)
    if not energy or max(energy) < 0.0001:
        # Silent clips cannot be meaningfully ranked: pick evenly spaced candidates.
        starts = np.linspace(0, max_start, min(count, max(1, int(duration / clip_length))), endpoint=True)
        return [(round(float(s), 1), round(clip_length, 1), 0.0) for s in starts]

    e = np.asarray(energy, dtype=np.float64)
    # Include regularly spaced windows, plus extra windows with a little lead-in
    # before especially active 3-second audio moments.
    smoothed = np.convolve(e, np.ones(3) / 3, mode="same")
    peaks = np.argsort(smoothed)[-min(40, len(smoothed)):]
    starts = {0.0, max_start}
    starts.update(float(min(max_start, s)) for s in np.arange(0, max_start + 1, 4.0))
    starts.update(float(min(max_start, max(0, int(p) - clip_length * .4))) for p in peaks)

    candidates = []
    for start in sorted(starts):
        i = int(start)
        segment = e[i:min(len(e), int(math.ceil(start + clip_length)))]
        if not segment.size:
            continue
        peak = float(np.percentile(segment, 95))
        avg = float(np.mean(segment))
        change = float(np.percentile(np.abs(np.diff(segment)), 90)) if segment.size > 1 else 0.0
        history = e[max(0, i - 60):i]
        baseline = float(np.median(history if history.size else e))
        novelty = min(3.0, max(0.0, (peak - baseline) / max(0.05, baseline)))
        score = .50 * peak + .20 * avg + .15 * change + .15 * novelty * peak
        candidates.append((start, clip_length, score))

    selected = []
    for start, length, score in sorted(candidates, key=lambda c: c[2], reverse=True):
        if any(max(0, min(start + length, s + l) - max(start, s)) > .20 * min(length, l)
               for s, l, _ in selected):
            continue
        selected.append((round(start, 1), round(length, 1), float(score)))
        if len(selected) == count:
            break
    return selected


def _font(size: int):
    for candidate in [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ]:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def create_overlay(destination: Path, creator: str, headline: str):
    """A clean 720x1280 transparent branding overlay for every short."""
    im = Image.new("RGBA", (720, 1280), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((34, 40, 686, 122), radius=22, fill=(13, 14, 21, 219))
    d.rounded_rectangle((48, 60, 61, 103), radius=5, fill=(246, 108, 63, 255))
    d.text((80, 58), "MOMENTRAID / LIVE", font=_font(29), fill="white")
    d.rounded_rectangle((34, 1040, 686, 1242), radius=25, fill=(9, 10, 17, 226))
    # Wrap custom titles across two lines, truncating if the input won't fit.
    title_font = _font(30)
    words = headline.upper().split()
    lines = []
    current = ""
    for word in words:
        candidate = (current + " " + word).strip()
        if title_font.getlength(candidate) <= 588:
            current = candidate
        else:
            if current:
                lines.append(current)
                current = word
            else:
                lines.append(word)
                current = ""
    if current:
        lines.append(current)
    if len(lines) > 2:
        lines = lines[:2]
        while title_font.getlength(lines[1] + "...") > 588 and lines[1]:
            lines[1] = lines[1][:-1]
        lines[1] += "..."
    for i, line in enumerate(lines[:2]):
        d.text((57, 1072 + i * 43), line, font=title_font, fill=(255, 244, 229, 255))
    d.text((58, 1184), ("SOURCE: " + creator)[:50], font=_font(20), fill=(195, 204, 214, 255))
    im.save(destination)


def render_short(source: Path, destination: Path, start: float, length: float,
                 creator: str = "YOUR VIDEO", headline: str = "LIVE HIGHLIGHT",
                 subtitles: bool = False, layout: str = "blur", focus: float = 50) -> None:
    """Render a 720x1280 Short with the full scene or a controllable portrait crop."""
    if layout not in ("blur", "focus", "auto"):
        raise ValueError("Unknown output layout")
    if not math.isfinite(focus) or not 0 <= focus <= 100:
        raise ValueError("Focus must be from 0 to 100")
    if layout == "auto":
        focus = auto_focus(source, start, length)
        layout = "focus"
    destination.parent.mkdir(parents=True, exist_ok=True)
    overlay = destination.with_suffix(".png")
    create_overlay(overlay, creator, headline)
    if layout == "focus":
        # A true 9:16 crop; focus=0 chooses left, 50 center, 100 right.
        # No AI tracking here — the user chooses the horizontal framing.
        offset = focus / 100.0
        filter_graph = (
            "[0:v]scale=720:1280:force_original_aspect_ratio=increase,"
            f"crop=720:1280:x='(iw-ow)*{offset:.3f}':y='(ih-oh)/2',setsar=1[composed];"
            "[composed][1:v]overlay=0:0:format=auto,format=yuv420p[out]"
        )
    else:
        # Blurred background retains HUD, facecam and the entire gameplay frame.
        filter_graph = (
            "[0:v]split=2[bg0][fg0];"
            "[bg0]scale=720:1280:force_original_aspect_ratio=increase,"
            "crop=720:1280,boxblur=25:4[bg];"
            "[fg0]scale=720:720:force_original_aspect_ratio=decrease,setsar=1[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2[composed];"
            "[composed][1:v]overlay=0:0:format=auto,format=yuv420p[out]"
        )
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-ss", str(start), "-t", str(length), "-i", str(source), "-i", str(overlay),
        "-filter_complex", filter_graph, "-map", "[out]", "-map", "0:a?",
        "-t", str(length), "-r", "30", "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", "-shortest", str(destination),
    ]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if done.returncode:
            raise ProcessingError("Failed to render a clip: " + done.stderr[-700:])
        if subtitles:
            add_local_subtitles(destination)
    finally:
        overlay.unlink(missing_ok=True)


def _ass_timestamp(seconds: float) -> str:
    cs = round(max(seconds, 0) * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02}:{cs // 100 % 60:02}.{cs % 100:02}"


def add_local_subtitles(clip: Path) -> bool:
    """Optional on-device transcription using faster-whisper. Returns false if not installed."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return False
    # This feature downloads an open-source model on first use.
    model = WhisperModel(os.getenv("WHISPER_MODEL", "tiny"), device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(clip), beam_size=1, word_timestamps=True, vad_filter=True)
    words = []
    for segment in segments:
        for word in segment.words or []:
            if word.start is not None and word.end is not None:
                words.append((word.start, word.end, word.word.strip()))
    if not words:
        return False
    chunks = [words[i:i + 4] for i in range(0, len(words), 4)]
    header = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 720\nPlayResY: 1280\n"
              "[V4+ Styles]\n"
              "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
              "Style: Caption,DejaVu Sans,50,&H00FFFFFF,&H0000FFFF,&H00000000,&H90000000,-1,0,0,0,100,100,1,0,1,3,1,2,45,45,225,1\n"
              "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    events = []
    for group in chunks:
        statement = " ".join(w[2] for w in group).upper()
        statement = statement.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")
        events.append(f"Dialogue: 0,{_ass_timestamp(group[0][0])},{_ass_timestamp(group[-1][1])},Caption,,0,0,0,,{statement}\n")
    ass_path = clip.with_suffix(".ass")
    ass_path.write_text(header + "".join(events), encoding="utf-8")
    output = clip.with_name(clip.stem + "_subtitled.mp4")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
           "-i", str(clip), "-vf", f"ass={ass_path.name}",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-c:a", "copy",
           "-movflags", "+faststart", str(output)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=900, cwd=clip.parent)
        if result.returncode:
            return False
        shutil.move(str(output), str(clip))
        return True
    finally:
        output.unlink(missing_ok=True)
        ass_path.unlink(missing_ok=True)


def make_highlights(source: Path, output_dir: Path, creator: str, count: int = 5,
                    subtitles: bool = False, on_clip=None, layout: str = "blur",
                    focus: float = 50, headline: str = "LIVE HIGHLIGHT") -> list[dict]:
    duration = ffprobe_duration(source)
    curve = energy_curve(source)
    picks = choose_highlights(curve, duration, count=count)
    if not picks:
        raise ProcessingError("No usable highlights could be found")
    results = []
    for n, (start, length, score) in enumerate(picks, 1):
        destination = output_dir / f"highlight_{n:02d}.mp4"
        render_short(source, destination, start, length, creator, headline,
                     subtitles=subtitles, layout=layout, focus=focus)
        result = {"name": destination.name, "path": str(destination), "start": round(start, 1),
                  "length": round(length, 1), "score": round(score, 5)}
        results.append(result)
        if on_clip:
            on_clip(result)
    return results