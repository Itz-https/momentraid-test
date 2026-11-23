"""Create highlights from finalized recording segments using local processing."""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Callable

import montage
from engine import (FacecamCrop, PanelOffsets, ProcessingError, ffprobe_duration, validate_facecam_crop,
                    validate_gameplay_crop)

SEGMENT_NAME = re.compile(r"part_(\d{4,})\.mkv$")
DEFAULT_SEGMENT_SECONDS = 120


def closed_segments(folder: Path, finished: bool) -> list[Path]:
    """List contiguous segments, leaving out the one FFmpeg may still be writing."""
    numbered = []
    for path in folder.glob("part_*.mkv"):
        match = SEGMENT_NAME.fullmatch(path.name)
        if match and path.is_file():
            numbered.append((int(match[1]), path))
    numbered.sort()
    # The next file signals closure even before it has any bytes.
    if not finished:
        numbered = numbered[:-1]
    elif numbered and numbered[-1][1].stat().st_size == 0:
        numbered.pop()
    for expected, (number, part) in enumerate(numbered):
        if number != expected or part.stat().st_size == 0:
            raise ProcessingError("Recording segment index gap; cannot safely map timestamps")
    return [part for _, part in numbered]


def watch_closed_segments(folder: Path, writer_done: threading.Event,
                          on_segment: Callable[[Path, int, float], None], *,
                          stop: threading.Event | None = None, interval: float = 2.0,
                          shutdown: threading.Event | None = None,
                          on_error: Callable[[str], None] | None = None) -> dict:
    """Dispatch each finalized segment once with its index and stream offset."""
    cursor = processed = problems = 0
    offset = 0.0
    while True:
        if (stop is not None and stop.is_set()) or (shutdown is not None and shutdown.is_set()):
            break

        finished = writer_done.is_set()
        try:
            closed = closed_segments(folder, finished)
        except (ProcessingError, OSError) as exc:
            problems += 1
            if on_error:
                on_error(str(exc))
            break

        if cursor >= len(closed):
            if finished:
                break
            writer_done.wait(timeout=interval)
            continue

        part = closed[cursor]
        try:
            duration = ffprobe_duration(part)
        except (ProcessingError, OSError, TimeoutExpired) as exc:
            problems += 1
            if on_error:
                on_error(f"Could not read the duration of segment {cursor + 1}: {exc}")
            break

        try:
            on_segment(part, cursor, offset)
            processed += 1
        except Exception as exc:
            problems += 1
            if on_error:
                on_error(f"Segment {cursor + 1}: {type(exc).__name__}: {exc}")
        cursor += 1
        offset += duration

    return {"processed_segments": processed, "failed_segments": problems}


def render_live_segment(source: Path, index: int, offset: float,
                        output_root: Path, creator: str, *,
                        layout: str = "blur", facecam: str = "top-left",
                        facecam_crop: FacecamCrop | None = None,
                        gameplay_crop: FacecamCrop | None = None,
                        panel_offsets: PanelOffsets | None = None,
                        quality_picker: Callable | None = None,
                        on_clip: Callable[[dict], None] | None = None) -> None:
    """Render a vertical highlight from one segment and publish its stream timestamps."""
    output_dir = output_root / f"live_{index:04d}"
    options = {"layout": layout, "facecam": facecam}
    facecam_crop = validate_facecam_crop(facecam_crop)
    if facecam_crop is not None:
        options["facecam_crop"] = facecam_crop
    gameplay_crop = validate_gameplay_crop(gameplay_crop)
    if gameplay_crop is not None:
        options["gameplay_crop"] = gameplay_crop
    if panel_offsets is not None:
        options["panel_offsets"] = panel_offsets
    if quality_picker is None:
        clips = montage.make_montage(source, output_dir, creator,
                                     headline="LIVE HIGHLIGHT", **options)
    else:
        clips = quality_picker(source, output_dir, creator, **options)
    manifest = output_dir / "cut_list.json"
    if manifest.is_file():
        timeline = json.loads(manifest.read_text(encoding="utf-8"))
        timeline["stream_offset_seconds"] = round(offset, 2)
        timeline["stream_window_start_segment"] = index
        timeline["stream_primary_segments"] = 1
        for shot in timeline.get("segments", []):
            shot["stream_start"] = round(offset + shot["start"], 2)
        manifest.write_text(json.dumps(timeline, indent=2), encoding="utf-8")
    if on_clip:
        for clip in clips:
            on_clip({**clip, "start": round(offset + clip["start"], 2)})
