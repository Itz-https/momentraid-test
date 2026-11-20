"""MomentRaid Live: local highlight selection and vertical-video rendering.

Highlight selection uses changes in audio activity.
"""
from __future__ import annotations

import math
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from auto_focus import auto_focus


FACE_CAM_PRESETS = ("top-left", "top-right", "bottom-left", "bottom-right")
FacecamCrop = tuple[float, float, float, float]


class ProcessingError(RuntimeError):
    pass


def validate_facecam_crop(crop: FacecamCrop | list[float] | None) -> FacecamCrop | None:
    """Normalize an optional rectangle given as fractions of the displayed source frame."""
    if crop is None:
        return None
    if (not isinstance(crop, (list, tuple)) or len(crop) != 4
            or any(isinstance(value, bool) or not isinstance(value, (int, float))
                   or not 0 <= value <= 1 for value in crop)):
        raise ValueError("Facecam crop must contain four numbers between 0 and 1.")
    x, y, width, height = map(float, crop)
    if (x >= 1 or y >= 1 or width <= 0 or height <= 0
            or x + width > 1 + 1e-9 or y + height > 1 + 1e-9):
        raise ValueError("The facecam crop must have a positive size and fit within the source frame.")
    return x, y, min(width, 1 - x), min(height, 1 - y)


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
                 layout: str = "blur", focus: float = 50, facecam: str = "top-left",
                 facecam_crop: FacecamCrop | None = None) -> None:
    """Render a 720x1280 Short in the requested layout."""
    if layout not in ("blur", "focus", "auto", "split"):
        raise ValueError("Unknown output layout")
    if not math.isfinite(focus) or not 0 <= focus <= 100:
        raise ValueError("Focus must be from 0 to 100")
    facecam_crop = validate_facecam_crop(facecam_crop)
    if layout == "split" and facecam_crop is None and facecam not in FACE_CAM_PRESETS:
        raise ValueError("Choose a facecam corner")
    if layout == "auto":
        focus = auto_focus(source, start, length)
        layout = "focus"
    destination.parent.mkdir(parents=True, exist_ok=True)
    overlay = destination.with_suffix(".png")
    create_overlay(overlay, creator, headline)
    if layout == "focus":
        # A true 9:16 crop; focus=0 chooses left, 50 center, 100 right.
        offset = focus / 100.0
        filter_graph = (
            "[0:v]scale=720:1280:force_original_aspect_ratio=increase,"
            f"crop=720:1280:x='(iw-ow)*{offset:.3f}':y='(ih-oh)/2',setsar=1[composed];"
        )
    elif layout == "split":
        if facecam_crop is None:
            # Treat roughly the selected corner's outer third as the embedded webcam.
            x = "iw-ow" if facecam.endswith("right") else "0"
            y = "ih-oh" if facecam.startswith("bottom") else "0"
            webcam_filter = (
                "crop=w='max(2,trunc(iw*0.30/2)*2)':"
                f"h='max(2,trunc(ih*0.34/2)*2)':x={x}:y={y},"
                "scale=720:480:force_original_aspect_ratio=increase,crop=720:480,setsar=1"
            )
        else:
            left, top, width, height = facecam_crop
            right, bottom = min(1.0, left + width), min(1.0, top + height)
            x = f"floor(iw*{left:.17g})"
            y = f"floor(ih*{top:.17g})"
            # Round outward to source pixels and fit the whole crop below the title bar.
            webcam_filter = (
                f"crop=w='max(1,ceil(iw*{right:.17g})-{x})':"
                f"h='max(1,ceil(ih*{bottom:.17g})-{y})':x='{x}':y='{y}':exact=1,"
                "scale=w='max(2,trunc(min(720,344*dar)/2)*2)':"
                "h='max(2,trunc(min(344,720/dar)/2)*2)',setsar=1,"
                "pad=720:480:x=(ow-iw)/2:y=136+(344-ih)/2:color=0x101018"
            )
        filter_graph = (
            "[0:v]split=3[corner][game_background][game_foreground];"
            f"[corner]{webcam_filter},format=yuv420p[webcam];"
            "[game_background]scale=180:200:force_original_aspect_ratio=increase,"
            "crop=180:200,boxblur=10:2,eq=brightness=-0.12,"
            "scale=720:800,setsar=1,format=yuv420p[play_backdrop];"
            "[game_foreground]scale=720:560:force_original_aspect_ratio=decrease:"
            "force_divisible_by=2,setsar=1[game];"
            # Center the full scene above the branding and headline area.
            "[play_backdrop][game]overlay=(W-w)/2:(560-h)/2[gameplay];"
            "[webcam][gameplay]vstack=inputs=2[composed];"
        )
    else:
        # Blurred background retains HUD, facecam and the entire gameplay frame.
        filter_graph = (
            "[0:v]split=2[bg0][fg0];"
            "[bg0]scale=720:1280:force_original_aspect_ratio=increase,"
            "crop=720:1280,boxblur=25:4[bg];"
            "[fg0]scale=720:720:force_original_aspect_ratio=decrease,setsar=1[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2[composed];"
        )
    filter_graph += "[composed][1:v]overlay=0:0:format=auto,format=yuv420p[out]"
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-ss", str(start), "-t", str(length), "-i", str(source), "-i", str(overlay),
        "-filter_complex_threads", "2", "-filter_complex", filter_graph,
        "-map", "[out]", "-map", "0:a?",
        "-t", str(length), "-r", "30", "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", "-shortest", str(destination),
    ]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if done.returncode:
            raise ProcessingError("Failed to render a clip: " + done.stderr[-700:])
    finally:
        overlay.unlink(missing_ok=True)


def make_highlights(source: Path, output_dir: Path, creator: str, count: int = 5,
                    on_clip=None, layout: str = "blur",
                    focus: float = 50, headline: str = "LIVE HIGHLIGHT",
                    facecam: str = "top-left", facecam_crop: FacecamCrop | None = None) -> list[dict]:
    facecam_crop = validate_facecam_crop(facecam_crop)
    duration = ffprobe_duration(source)
    curve = energy_curve(source)
    picks = choose_highlights(curve, duration, count=count)
    if not picks:
        raise ProcessingError("No usable highlights could be found")
    results = []
    for n, (start, length, score) in enumerate(picks, 1):
        destination = output_dir / f"highlight_{n:02d}.mp4"
        render_short(source, destination, start, length, creator, headline,
                     layout=layout, focus=focus, facecam=facecam, facecam_crop=facecam_crop)
        result = {"name": destination.name, "path": str(destination), "start": round(start, 1),
                  "length": round(length, 1), "score": round(score, 5)}
        results.append(result)
        if on_clip:
            on_clip(result)
    return results
