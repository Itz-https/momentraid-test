"""Incremental stream segment observer and bounded rolling highlight editor.

This module does not capture streams itself. The recorder writes segment files;
a segment is safe to read only after the NEXT file starts (or recording ends).
Primary 2-segment windows include one completed segment before and after
for buildup/payoff context; AI clips are selected only from the primary span.
AI uploads are opt-in; offline mode does not send footage to Google.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Callable

from engine import ProcessingError, ffprobe_duration

SEGMENT_NAME = re.compile(r"part_(\d{4})\.mkv$")
DEFAULT_SEGMENT_SECONDS = 120
PRIMARY_SEGMENTS = 2
LOOKAHEAD_SEGMENTS = 1


def _files(folder: Path, finished: bool) -> list[Path]:
    """Contiguous closed segments, excluding the segment FFmpeg may be writing."""
    parts = sorted(p for p in folder.glob("part_*.mkv")
                   if SEGMENT_NAME.fullmatch(p.name) and p.is_file() and p.stat().st_size > 1024)
    if not parts:
        return []
    # If no next file exists, the final file can still be actively written.
    if not finished:
        parts = parts[:-1]
    # A missing numbered segment indicates a recording gap; don't mis-map times.
    for i, part in enumerate(parts):
        if part.name != f"part_{i:04d}.mkv":
            raise ProcessingError("Recording segment index gap; cannot safely map timestamps")
    return parts


def watch_closed_segments(folder: Path, writer_done: threading.Event,
                          on_window: Callable[[list[Path], int, int, float], None],
                          *, stop: threading.Event | None = None, interval: float = 2.0,
                          on_error: Callable[[str], None] | None = None,
                          primary_size: int = PRIMARY_SEGMENTS,
                          lookahead: int = LOOKAHEAD_SEGMENTS,
                          lookbehind: int = 1) -> dict:
    """Dispatch windows while the writer is still running.

    on_window(window_files, n_primary_files, first_segment_index, source_offset_s)
    receives stable CLOSED files only. A one-segment lookahead protects events
    near the end of each primary window. Errors are logged but do not stop capture.
    """
    cursor = 0
    processed = 0
    problems = 0
    duration_cache: dict[str, float] = {}
    while True:
        if stop is not None and stop.is_set():
            break
        finished = writer_done.is_set()
        try:
            closed = _files(folder, finished)
        except (ProcessingError, OSError) as exc:
            problems += 1
            if on_error:
                on_error(str(exc))
            break
        available = len(closed) - cursor
        if available <= 0 and finished:
            break
        if (not finished and available < primary_size + lookahead) or (finished and available == 0):
            if writer_done.wait(timeout=interval):
                continue
            continue
        n_primary = min(primary_size, available) if finished else primary_size
        end = min(len(closed), cursor + n_primary + (0 if finished else lookahead))
        # Even at the end, include subsequent closed segments for payoff context.
        if finished:
            end = min(len(closed), cursor + n_primary + lookahead)
        window_begin = max(0, cursor - lookbehind)
        window = closed[window_begin:end]
        offset = 0.0
        try:
            for part in closed[:window_begin]:
                key = str(part)
                if key not in duration_cache:
                    duration_cache[key] = ffprobe_duration(part)
                offset += duration_cache[key]
            # Read completed primary files only, not the still-open next file.
            on_window(window, n_primary, cursor, offset)
            processed += 1
        except Exception as exc:
            problems += 1
            if on_error:
                on_error(f"Window {cursor}: {type(exc).__name__}: {exc}")
        cursor += n_primary
        # Process at most one batch per iteration, so we can stop promptly.
    return {"processed_windows": processed, "failed_windows": problems}


def _concat(files: list[Path], output: Path) -> None:
    """Losslessly remux recorder-owned segments into a seekable video."""
    if not files:
        raise ProcessingError("No closed recording chunks to process")
    manifest = output.parent / "parts.txt"
    # Files have fixed generated names and are stored in the same folder.
    manifest.write_text("".join(f"file '{p.absolute().as_posix()}'\n" for p in files), encoding="utf-8")
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", "-f", "concat",
           "-safe", "0", "-i", str(manifest), "-c", "copy", "-movflags", "+faststart", str(output)]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if done.returncode or not output.exists() or output.stat().st_size < 1024:
            raise ProcessingError("Failed to remux livestream excerpts: " + done.stderr[-350:])
    finally:
        manifest.unlink(missing_ok=True)


def render_live_window(files: list[Path], primary_count: int, start_index: int,
                       source_offset: float, output_root: Path, creator: str,
                       *, ai_key: str = "", subtitles: bool = False,
                       on_clip: Callable[[dict], None] | None = None) -> bool:
    """Create a near-live highlight without stopping the ongoing recorder.

    In AI mode, filter for climaxes in the PRIMARY files; the later segment
    provides aftermath, not duplicate highlights for the next window.
    Return False when no completed interesting event was found in this window.
    """
    if not files or not 1 <= primary_count <= len(files):
        raise ValueError("Invalid closed-window segment count")
    first_segment_number = int(files[0].stem.split("_")[-1])
    prior_count = start_index - first_segment_number
    if not 0 <= prior_count <= 1 or prior_count + primary_count > len(files):
        raise ValueError("Invalid primary span relative to context files")
    before_primary = sum(ffprobe_duration(p) for p in files[:prior_count])
    primary_end = before_primary + sum(
        ffprobe_duration(p) for p in files[prior_count:prior_count + primary_count])
    output_dir = output_root / f"live_{start_index:04d}"
    with tempfile.TemporaryDirectory(prefix="momentraid-live-") as temp_dir:
        temp = Path(temp_dir)
        source = temp / "window.mp4"
        # Offline mode should not analyze future (lookahead-only) footage,
        # which would otherwise reappear in the next window.
        selected_files = files if ai_key else files[prior_count:prior_count + primary_count]
        _concat(selected_files, source)
        if ai_key:
            from ai_editor import analyze_with_gemini, make_ai_story_reel
            def select_primary(video: Path, duration: float, key: str):
                candidates = analyze_with_gemini(video, duration, key)
                return [c for c in candidates if before_primary <= c["climax"] < primary_end - 0.01]
            try:
                results = make_ai_story_reel(source, output_dir, creator, ai_key,
                                             headline="LIVE GAMEPLAY HIGHLIGHTS", layout="auto",
                                             subtitles=subtitles, analyzer=select_primary)
            except ProcessingError as exc:
                # No finished events in this batch is NOT a recording failure.
                if "No complete" in str(exc) or "couldn't identify a completed" in str(exc):
                    return False
                raise
        else:
            from montage import make_montage
            results = make_montage(source, output_dir, creator,
                                   headline="LIVE HIGHLIGHT (OFFLINE)", layout="blur",
                                   subtitles=subtitles)
        if not results:
            return False
        manifest = output_dir / "cut_list.json"
        if manifest.is_file():
            timeline = json.loads(manifest.read_text(encoding="utf-8"))
            timeline["stream_offset_seconds"] = round(source_offset, 2)
            timeline["stream_window_start_segment"] = start_index
            timeline["stream_primary_segments"] = primary_count
            timeline["stream_lookbehind_seconds"] = round(before_primary, 2)
            effective_offset = source_offset if ai_key else source_offset + before_primary
            for shot in timeline.get("segments", []):
                shot["stream_start"] = round(effective_offset + shot["start"], 2)
                if "climax" in shot:
                    shot["stream_climax"] = round(effective_offset + shot["climax"], 2)
            manifest.write_text(json.dumps(timeline, indent=2), encoding="utf-8")
        for result in results:
            if on_clip:
                # Offline mode omits the lookbehind and thus has a later time origin.
                offset = source_offset if ai_key else source_offset + before_primary
                on_clip({**result, "start": round(offset + result["start"], 2)})
        return True