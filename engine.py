"""MomentRaid Live: local highlight selection and vertical-video rendering.

Highlight selection uses changes in audio activity.
"""
from __future__ import annotations

import math
import os
import signal
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import BinaryIO

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from auto_focus import auto_focus


FACE_CAM_PRESETS = ("top-left", "top-right", "bottom-left", "bottom-right")
REEL_LAYOUTS = ("stack", "overlay")
PanelOffsets = dict[str, tuple[float, float]]
FacecamCrop = tuple[float, float, float, float]
RENDER_TIMEOUT_SECONDS = 900
RENDER_LOCK = threading.Lock()


class ProcessingError(RuntimeError):
    pass


def validate_facecam_crop(crop: FacecamCrop | list[float] | None) -> FacecamCrop | None:
    """Normalize an optional rectangle given as fractions of the displayed source frame."""
    return _validate_crop(crop, "Facecam")


def validate_gameplay_crop(crop: FacecamCrop | list[float] | None) -> FacecamCrop | None:
    """Normalize an optional gameplay rectangle."""
    return _validate_crop(crop, "Gameplay")


def _validate_crop(crop: FacecamCrop | list[float] | None, label: str) -> FacecamCrop | None:
    if crop is None:
        return None
    if (not isinstance(crop, (list, tuple)) or len(crop) != 4
            or any(isinstance(value, bool) or not isinstance(value, (int, float))
                   or not 0 <= value <= 1 for value in crop)):
        raise ValueError(f"{label} crop must contain four numbers between 0 and 1.")
    x, y, width, height = map(float, crop)
    if (x >= 1 or y >= 1 or width <= 0 or height <= 0
            or x + width > 1 + 1e-9 or y + height > 1 + 1e-9):
        raise ValueError(f"The {label.lower()} crop must have a positive size and fit within the source frame.")
    return x, y, min(width, 1 - x), min(height, 1 - y)


def validate_panel_offsets(offsets: PanelOffsets | None) -> PanelOffsets | None:
    """Normalize optional shifts from the preset, as fractions of the output frame."""
    if offsets is None:
        return None
    if not isinstance(offsets, dict):
        raise ValueError("Choose valid facecam and gameplay positions.")
    positions = {}
    for area, values in offsets.items():
        if (area not in {"facecam", "gameplay"} or not isinstance(values, (tuple, list)) or len(values) != 2
                or any(isinstance(value, bool) or not isinstance(value, (float, int))
                       or not -1 <= value <= 1 for value in values)):
            raise ValueError("Choose valid facecam and gameplay positions.")
        x, y = map(float, values)
        if x or y:
            positions[area] = x, y
    return positions or None


def _video_start(path: Path) -> float:
    """Seconds into the file where the first video frame is; 0 if unknown."""
    if not path.is_file():
        return 0.0
    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=start_time",
                             "-of", "default=noprint_wrappers=1:nokey=1", str(path)], capture_output=True, text=True, timeout=45)
    try:
        value = float(result.stdout.strip())
    except ValueError:
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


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
    probe = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
        "-of", "csv=p=0", str(path),
    ], capture_output=True, text=True, timeout=45)
    if probe.returncode:
        raise ProcessingError("Could not check the recording for audio: " + probe.stderr[-350:])
    if not probe.stdout.strip():
        return []
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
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
        return [(round(float(s), 1), round(clip_length, 1) or clip_length, 0.0) for s in starts]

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
    for start, seconds, score in sorted(candidates, key=lambda c: c[2], reverse=True):
        if any(max(0, min(start + seconds, other_start + other_length) - max(start, other_start))
               > .20 * min(seconds, other_length) for other_start, other_length, _ in selected):
            continue
        selected.append((round(start, 1), round(seconds, 1), float(score)))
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


def _crop_filter(crop: FacecamCrop) -> str:
    left, top, width, height = crop
    right, bottom = min(1.0, left + width), min(1.0, top + height)
    x = f"floor(iw*{left:.17g})"
    y = f"floor(ih*{top:.17g})"
    # Round outward to source pixels so the chosen rectangle remains covered.
    return (f"crop=w='max(1,ceil(iw*{right:.17g})-{x})':"
            f"h='max(1,ceil(ih*{bottom:.17g})-{y})':x='{x}':y='{y}':exact=1")


def _cover(width: int, height: int) -> str:
    # Crop before scaling so an unusually narrow selection cannot create a huge intermediate frame.
    return (f"crop=w='max(1,min(iw,round(iw*{width}/{height}/dar)))':"
            f"h='max(1,min(ih,round(ih*dar*{height}/{width})))':exact=1,"
            f"scale={width}:{height}:flags=lanczos,setsar=1")


def _fit(width: int, height: int) -> str:
    return (f"scale=w='max(2,trunc(min({width},{height}*dar)/2)*2)':"
            f"h='max(2,trunc(min({height},{width}/dar)/2)*2)',setsar=1")


def _render_hook(destination: Path, text: str, center_y: int) -> None:
    font = _font(36)
    lines = []
    text = " ".join(text.split())[:160]
    for index in range(2):
        if font.getlength(text) <= 610:
            lines.append(text)
            break
        end = len(text)
        suffix = "…" if index else ""
        while font.getlength(text[:end].rstrip() + suffix) > 610:
            end -= 1
        word_end = text.rfind(" ", 0, end + 1)
        lines.append(text[:word_end if word_end > 0 else end].rstrip() + suffix)
        text = text[word_end if word_end > 0 else end:].lstrip()
    image = Image.new("RGBA", (720, 1280))
    draw = ImageDraw.Draw(image)
    text_width = math.ceil(max(font.getlength(line) for line in lines))
    half_width = text_width / 2 + 22
    half_height = (len(lines) * 44 + 18) / 2
    draw.rounded_rectangle((360 - half_width, center_y - half_height,
                            360 + half_width, center_y + half_height),
                           radius=18, fill=(10, 12, 18, 220))
    draw.multiline_text((360, center_y), "\n".join(lines), font=font, anchor="mm",
                        align="center", spacing=6, fill=(255, 249, 235, 255))
    image.save(destination)


def _rounded_camera_mask(destination: Path) -> None:
    # One supersampled mask is reused for every frame.
    size = (284, 200)
    mask = Image.new("L", (size[0] * 3, size[1] * 3))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, mask.width - 1, mask.height - 1),
                                            radius=26 * 3, fill=255)
    mask.resize(size, Image.Resampling.LANCZOS).save(destination)


def _reel_filter_graph(layout: str, facecam: FacecamCrop, gameplay: FacecamCrop | None,
                       offsets: PanelOffsets | None) -> str:
    face = _crop_filter(facecam)
    game = f"{_crop_filter(gameplay)}," if gameplay is not None else ""
    positions = offsets or {}
    face_x, face_y = (round(value * size) for value, size in zip(positions.get("facecam", (0, 0)), (720, 1280)))
    game_x, game_y = (round(value * size) for value, size in zip(positions.get("gameplay", (0, 0)), (720, 1280)))
    start = "[0:v]split=2[face_in][game_in];"
    if layout == "stack":
        panels = (
            f"[face_in]{face},{_cover(720, 540)},format=yuv420p[face];"
            f"[game_in]{game}{_cover(720, 740)},format=yuv420p[game];"
        )
        if not positions:
            return start + panels + "[face][game]vstack=inputs=2[composed]"
        return (
            "[0:v]split=3[face_in][game_in][base];" + panels
            + "[base]scale=720:1280:flags=fast_bilinear,setsar=1,drawbox=c=0x101018:t=fill,format=yuv420p[backdrop];"
            f"[backdrop][game]overlay={game_x}:{540 + game_y}[with_game];"
            f"[with_game][face]overlay={face_x}:{face_y}[composed]"
        )
    return (
        start + f"[face_in]{face},{_cover(284, 200)},format=yuva420p[face];"
        "[face][1:v]alphamerge[rounded_face];"
        f"[game_in]{game}split=2[background][foreground];"
        f"[background]{_cover(180, 320)},boxblur=9:2,eq=brightness=-0.14:saturation=0.78,"
        "scale=720:1280,format=yuv420p[backdrop];"
        f"[foreground]{_fit(720, 588)},format=yuv420p[game];"
        f"[backdrop][game]overlay=(W-w)/2{game_x:+d}:462+(588-h)/2{game_y:+d}[with_game];"
        f"[with_game][rounded_face]overlay={398 + face_x}:{96 + face_y}[composed]"
    )


def _legacy_filter_graph(layout: str, focus: float, facecam: str,
                         facecam_crop: FacecamCrop | None) -> str:
    if layout == "focus":
        # A true 9:16 crop; focus=0 chooses left, 50 center, 100 right.
        offset = focus / 100.0
        return (
            "[0:v]scale=720:1280:force_original_aspect_ratio=increase,"
            f"crop=720:1280:x='(iw-ow)*{offset:.3f}':y='(ih-oh)/2',setsar=1[composed]"
        )
    if layout == "split":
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
            webcam_filter = (
                f"{_crop_filter(facecam_crop)},{_fit(720, 344)},"
                "pad=720:480:x=(ow-iw)/2:y=136+(344-ih)/2:color=0x101018"
            )
        return (
            "[0:v]split=3[corner][game_background][game_foreground];"
            f"[corner]{webcam_filter},format=yuv420p[webcam];"
            "[game_background]scale=180:200:force_original_aspect_ratio=increase,"
            "crop=180:200,boxblur=10:2,eq=brightness=-0.12,"
            "scale=720:800,setsar=1,format=yuv420p[play_backdrop];"
            "[game_foreground]scale=720:560:force_original_aspect_ratio=decrease:"
            "force_divisible_by=2,setsar=1[game];"
            # Center the full scene above the branding and headline area.
            "[play_backdrop][game]overlay=(W-w)/2:(560-h)/2[gameplay];"
            "[webcam][gameplay]vstack=inputs=2[composed]"
        )
    # Blurred background retains HUD, facecam and the entire gameplay frame.
    return (
        "[0:v]split=2[bg0][fg0];"
        "[bg0]scale=720:1280:force_original_aspect_ratio=increase,"
        "crop=720:1280,boxblur=25:4[bg];"
        "[fg0]scale=720:720:force_original_aspect_ratio=decrease,setsar=1[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2[composed]"
    )


def _render_failure(diagnostics: BinaryIO, reason: str) -> ProcessingError:
    size = diagnostics.seek(0, os.SEEK_END)
    diagnostics.seek(max(0, size - 4096))
    detail = " ".join(diagnostics.read().decode("utf-8", errors="replace").split())
    if len(detail) > 240:
        detail = f"{detail[:117].rstrip()} … {detail[-120:].lstrip()}"
    detail = detail or "FFmpeg provided no diagnostic output."
    return ProcessingError(f"Failed to render a clip. {reason} {detail}")


def run_clip_render(command: list[str], output: Path) -> None:
    with RENDER_LOCK, tempfile.TemporaryFile(dir=output.parent) as diagnostics:
        try:
            done = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=diagnostics,
                                  timeout=RENDER_TIMEOUT_SECONDS, cwd=output.parent)
        except subprocess.TimeoutExpired as exc:
            reason = f"FFmpeg timed out after {RENDER_TIMEOUT_SECONDS} seconds."
            raise _render_failure(diagnostics, reason) from exc
        except FileNotFoundError as exc:
            raise ProcessingError("Failed to render a clip. Install FFmpeg and make sure it is on PATH.") from exc
        except OSError as exc:
            raise ProcessingError(f"Failed to render a clip. Could not start FFmpeg. {exc}") from exc
        if done.returncode:
            reason = f"FFmpeg exited with code {done.returncode}."
            if done.returncode < 0 and os.name == "posix":
                number = -done.returncode
                try:
                    label = f"{number} ({signal.Signals(number).name})"
                except ValueError:
                    label = str(number)
                reason = f"FFmpeg was terminated by signal {label}."
            raise _render_failure(diagnostics, reason)
    if not output.is_file() or output.stat().st_size == 0:
        raise ProcessingError("Failed to render a clip. FFmpeg produced no output file.")


def render_short(source: Path, destination: Path, start: float, length: float,
                 creator: str = "YOUR VIDEO", headline: str = "LIVE HIGHLIGHT",
                 layout: str = "blur", focus: float = 50, facecam: str = "top-left",
                 facecam_crop: FacecamCrop | None = None,
                 gameplay_crop: FacecamCrop | None = None, hook: str = "",
                 panel_offsets: PanelOffsets | None = None) -> None:
    """Render a 720x1280 Short in the requested layout."""
    if layout not in ("blur", "focus", "auto", "split", *REEL_LAYOUTS):
        raise ValueError("Unknown output layout")
    if not math.isfinite(focus) or not 0 <= focus <= 100:
        raise ValueError("Focus must be from 0 to 100")
    facecam_crop = validate_facecam_crop(facecam_crop)
    gameplay_crop = validate_gameplay_crop(gameplay_crop)
    panel_offsets = validate_panel_offsets(panel_offsets)
    reel = layout in REEL_LAYOUTS
    if reel and facecam_crop is None:
        raise ValueError("Draw a facecam crop for this layout.")
    if layout == "split" and facecam_crop is None and facecam not in FACE_CAM_PRESETS:
        raise ValueError("Choose a facecam corner")
    if layout == "auto":
        focus = auto_focus(source, start, length)
        layout = "focus"
    if source.resolve() == destination.resolve():
        raise ValueError("Choose a clip destination different from the recording.")
    # Recorded segments can start video a few seconds after audio; cutting before the first video frame freezes the start.
    start = max(start, _video_start(source))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".render-", dir=destination.parent) as scratch:
        temp = Path(scratch)
        inputs = []
        title = None
        if reel:
            filter_graph = _reel_filter_graph(layout, facecam_crop, gameplay_crop, panel_offsets)
            if layout == "overlay":
                mask = temp / "camera-mask.png"
                _rounded_camera_mask(mask)
                inputs.append(mask)
            if hook.strip():
                title = temp / "hook.png"
                _render_hook(title, hook, 500 if layout == "stack" else 350)
        else:
            filter_graph = _legacy_filter_graph(layout, focus, facecam, facecam_crop)
            title = temp / "branding.png"
            create_overlay(title, creator, headline)
        if title is not None:
            inputs.append(title)
            filter_graph += f";[composed][{len(inputs)}:v]overlay=0:0:format=auto,format=yuv420p[out]"
        else:
            filter_graph += ";[composed]format=yuv420p[out]"
        output = temp / "clip.mp4"
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-ss", str(start), "-t", str(length), "-threads:v", "2", "-i", str(source.absolute()),
            *(arg for path in inputs for arg in ("-i", str(path.absolute()))),
            "-filter_complex_threads", "2", "-filter_complex", filter_graph,
            "-map", "[out]", "-map", "0:a?",
            "-t", str(length), "-r", "30", "-c:v", "libx264", "-threads:v", "4", "-preset", "veryfast",
            "-crf", "22" if reel else "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", "-shortest", "-abort_on", "empty_output", str(output.absolute()),
        ]
        run_clip_render(cmd, output)
        output.replace(destination)


def make_highlights(source: Path, output_dir: Path, creator: str, count: int = 5,
                    on_clip=None, layout: str = "blur",
                    focus: float = 50, headline: str = "LIVE HIGHLIGHT",
                    facecam: str = "top-left", facecam_crop: FacecamCrop | None = None,
                    gameplay_crop: FacecamCrop | None = None, hook: str = "",
                    panel_offsets: PanelOffsets | None = None) -> list[dict]:
    facecam_crop = validate_facecam_crop(facecam_crop)
    gameplay_crop = validate_gameplay_crop(gameplay_crop)
    duration = ffprobe_duration(source)
    curve = energy_curve(source)
    picks = choose_highlights(curve, duration, count=count)
    if not picks:
        raise ProcessingError("No usable highlights could be found")
    results = []
    placement = {"panel_offsets": panel_offsets} if panel_offsets is not None else {}
    for n, (start, length, score) in enumerate(picks, 1):
        destination = output_dir / f"highlight_{n:02d}.mp4"
        render_short(source, destination, start, length, creator, headline,
                     layout=layout, focus=focus, facecam=facecam, facecam_crop=facecam_crop,
                     gameplay_crop=gameplay_crop, hook=hook, **placement)
        result = {"name": destination.name, "path": str(destination), "start": round(start, 1),
                  "length": round(length, 1), "score": round(score, 5)}
        results.append(result)
        if on_clip:
            on_clip(result)
    return results
