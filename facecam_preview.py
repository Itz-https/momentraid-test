"""Read a single preview frame from a channel's local MomentRaid capture."""

from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time


class PreviewError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


_CAPTURE_PART = re.compile(r"part_([0-9]{4,})\.mkv")
_FFMPEG_INPUT = [
    "-protocol_whitelist", "file", "-format_whitelist", "matroska",
    "-probesize", "2097152", "-analyzeduration", "1000000", "-f", "matroska",
]
_AVAILABLE_PREVIEWS = threading.BoundedSemaphore(2)
_FRAME_FRACTIONS = (0.08, 0.25, 0.43, 0.61, 0.79)
_FRAME_FALLBACKS = (0.0, 1.5, 3.0, 6.0, 10.0)
_MAX_PREVIEW_BYTES = 1024 * 1024


def _owned_sources(root: Path, job_id: str, status: str, recording: str):
    if not job_id or job_id in {".", ".."} or "/" in job_id or "\\" in job_id:
        return
    folder = root / job_id
    try:
        if folder.resolve() != folder or not folder.is_dir():
            return
        full = folder / "full_stream.mkv"
        if recording and Path(recording).absolute() == full and _local_file(full):
            yield full, True
        parts = []
        for entry in folder.iterdir():
            match = _CAPTURE_PART.fullmatch(entry.name)
            if match and not entry.is_symlink() and entry.is_file():
                parts.append((int(match[1]), entry))
        parts.sort(reverse=True)
        if status in {"recording", "stopping"} and parts:
            # A successor shows the writer finished the preceding file.
            for _, part in parts[1:3]:
                yield part, True
            if len(parts) == 1:
                yield parts[0][1], False
        else:
            for _, part in parts[:2]:
                yield part, True
    except (OSError, RuntimeError, ValueError):
        return


def _local_file(path: Path) -> bool:
    try:
        return path.resolve() == path and stat.S_ISREG(path.lstat().st_mode)
    except (OSError, RuntimeError, ValueError):
        return False


@contextmanager
def _open_source(path: Path):
    if not _local_file(path):
        raise FileNotFoundError(path)
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW") and Path("/dev/fd").is_dir():
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory = os.open(path.anchor, flags)
            stack.callback(os.close, directory)
            for part in path.parent.parts[1:]:
                directory = os.open(part, flags, dir_fd=directory)
                stack.callback(os.close, directory)
            file_descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, file_descriptor)
            if not stat.S_ISREG(os.fstat(file_descriptor).st_mode):
                raise FileNotFoundError(path)
            yield f"/dev/fd/{file_descriptor}", file_descriptor
    else:
        yield str(path), None


def _run(command: list[str], descriptor: int | None, deadline: float, limit: float) -> bytes:
    seconds_left = deadline - time.monotonic()
    if seconds_left <= 0:
        return b""
    options = {}
    if descriptor is not None:
        os.lseek(descriptor, 0, os.SEEK_SET)
        options["pass_fds"] = (descriptor,)
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=min(limit, seconds_left), check=False, **options)
    except subprocess.TimeoutExpired:
        return b""
    except FileNotFoundError as exc:
        if command[0] == "ffprobe":
            return b""
        raise PreviewError(503, "FFmpeg is required to create a capture preview.") from exc
    return result.stdout if result.returncode == 0 else b""


def _frame_time(source: str, descriptor: int | None, frame: int, known_complete: bool,
                deadline: float) -> float:
    if known_complete:
        metadata = _run([
            "ffprobe", "-v", "error", "-max_alloc", "134217728", *_FFMPEG_INPUT,
            "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
            source,
        ], descriptor, deadline, 2.5)
        try:
            duration = float(metadata)
            if math.isfinite(duration) and duration > 0:
                return duration * _FRAME_FRACTIONS[frame]
        except ValueError:
            pass
    return _FRAME_FALLBACKS[frame]


def _render_frame(source: str, descriptor: int | None, seconds: float, deadline: float) -> bytes:
    # A JPEG has square pixels. Preserve the source display aspect within the
    # preview's bounds, without enlarging low-resolution captures.
    scale = (
        "scale=w='max(2,trunc(min(min(960,iw),min(540,ih)*dar)/2)*2)':"
        "h='max(2,trunc(min(min(540,ih),min(960,iw)/dar)/2)*2)',setsar=1"
    )
    jpeg = _run([
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-max_alloc", "134217728",
        "-filter_threads", "1", "-threads", "1", "-max_pixels", "24000000",
        "-ss", f"{seconds:.3f}", *_FFMPEG_INPUT, "-i", source,
        "-map", "0:V:0", "-an", "-sn", "-dn", "-frames:v", "1",
        "-vf", scale,
        "-c:v", "mjpeg", "-threads", "1", "-q:v", "4", "-f", "image2pipe", "pipe:1",
    ], descriptor, deadline, 4.0)
    if len(jpeg) <= _MAX_PREVIEW_BYTES and jpeg.startswith(b"\xff\xd8\xff") and jpeg.endswith(b"\xff\xd9"):
        return jpeg
    return b""


def channel_facecam_preview(connect, recordings_root: Path, channel_id: str, frame: int = 0) -> bytes:
    """Return one JPEG without opening stream URLs or unrelated files."""
    if not isinstance(frame, int) or not 0 <= frame < len(_FRAME_FRACTIONS):
        raise PreviewError(400, "Choose preview frame 0–4.")
    with closing(connect()) as db:
        channel = db.execute("SELECT platform,rights FROM channels WHERE id=?", (channel_id,)).fetchone()
        if channel is None:
            raise PreviewError(404, "Creator not found.")
        platform, rights = channel
        if not rights or platform not in {"twitch", "youtube"}:
            raise PreviewError(403, "A preview requires permission to capture this creator's streams.")
        jobs = db.execute("""SELECT id,status,recording FROM jobs WHERE channel_id=? AND platform=?
                             ORDER BY rowid DESC LIMIT 16""", (channel_id, platform)).fetchall()

    if not _AVAILABLE_PREVIEWS.acquire(blocking=False):
        raise PreviewError(429, "Other previews are loading. Try again in a moment.")
    try:
        deadline = time.monotonic() + 10.0
        root = recordings_root.absolute()
        for job_id, status, recording in jobs:
            for path, complete in _owned_sources(root, job_id, status, recording):
                if time.monotonic() >= deadline:
                    break
                try:
                    with _open_source(path) as (source, descriptor):
                        seconds = _frame_time(source, descriptor, frame, complete, deadline)
                        jpeg = _render_frame(source, descriptor, seconds, deadline)
                        if not jpeg and seconds > 0:
                            jpeg = _render_frame(source, descriptor, 0, deadline)
                        if jpeg:
                            return jpeg
                except (OSError, ValueError):
                    continue
            if time.monotonic() >= deadline:
                break
    finally:
        _AVAILABLE_PREVIEWS.release()
    raise PreviewError(404, "No previewable capture yet. Try after the stream has recorded some footage.")
