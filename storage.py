"""Remove media owned by a job while retaining its processing history."""

from __future__ import annotations

from contextlib import ExitStack, closing
import os
from pathlib import Path
import re
import stat


TERMINAL_STATUSES = frozenset({"done", "failed", "interrupted", "cancelled"})
UPLOAD_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".webm"})
CAPTURE_FILE = re.compile(r"(?:full_stream|\.full_stream\.partial|part_[0-9]{4,})\.mkv")


class StorageError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _job_folder(root: Path, job_id: str) -> Path:
    if not job_id or job_id in {".", ".."} or "/" in job_id or "\\" in job_id:
        raise StorageError(409, "The media is outside its job's storage folder.")
    return root.absolute() / job_id


def _owned_path(value: str | Path, root: Path) -> Path:
    path = Path(value).absolute()
    try:
        relative = path.relative_to(root.absolute())
        if not relative.parts or ".." in relative.parts or path.resolve() != path:
            raise ValueError
    except (OSError, RuntimeError, ValueError) as exc:
        raise StorageError(409, "The media is outside its job's storage folder.") from exc
    return path


def _reference(value: str) -> Path | None:
    try:
        return Path(value).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _checked_size(info: os.stat_result) -> int:
    if not stat.S_ISREG(info.st_mode):
        raise StorageError(409, "The media path is not a regular file.")
    return info.st_size


def _regular_size(path: Path) -> int:
    try:
        return _checked_size(path.lstat())
    except FileNotFoundError:
        return 0


def _remove_file(path: Path, root: Path) -> int:
    _owned_path(path, root)
    try:
        if os.unlink in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            # Keep the unlink anchored to verified directories if a path is
            # concurrently replaced with a symlink.
            with ExitStack() as stack:
                directory = os.open(path.anchor, flags)
                stack.callback(os.close, directory)
                for part in path.parent.parts[1:]:
                    directory = os.open(part, flags, dir_fd=directory)
                    stack.callback(os.close, directory)
                size = _checked_size(os.lstat(path.name, dir_fd=directory))
                os.unlink(path.name, dir_fd=directory)
                return size
        size = _regular_size(path)
        path.unlink()
        return size
    except FileNotFoundError:
        return 0


def delete_clip(connect, clips_root: Path, clip_id: str) -> dict:
    """Delete a clip, its edited export, and its cut list when unshared."""
    try:
        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT job_id,path,edited_path FROM clips WHERE id=?", (clip_id,)).fetchone()
            if row is None:
                raise StorageError(404, "Clip not found.")
            job_folder = _job_folder(clips_root, row[0])
            clip = _owned_path(row[1], job_folder)
            exports = {clip}
            if row[2]:
                exports.add(_owned_path(row[2], job_folder))
            for path in exports:
                if path.suffix.lower() != ".mp4":
                    raise StorageError(409, "The clip path is not an exported video.")
                _regular_size(path)
            other_clips = {
                _reference(path)
                for other in db.execute("SELECT path,edited_path FROM clips WHERE id!=?", (clip_id,))
                for path in other if path
            }
            other_folders = {path.parent for path in other_clips if path is not None}

            freed = 0
            manifest = clip.parent / "cut_list.json"
            if clip.parent not in other_folders and not manifest.is_symlink() and manifest.is_file():
                freed += _remove_file(manifest, job_folder)
            for path in exports - other_clips:
                freed += _remove_file(path, job_folder)
            db.execute("DELETE FROM clips WHERE id=?", (clip_id,))
    except OSError as exc:
        raise StorageError(500, "The clip could not be removed from storage. Try again.") from exc
    return {"ok": True, "clip_id": clip_id, "bytes_freed": freed}


def _recording_files(job, uploads_root: Path, recordings_root: Path) -> list[Path]:
    job_id, platform, recording = job["id"], job["platform"], job["recording"]
    if platform == "demo":
        raise StorageError(409, "The demo uses a recording owned by another job.")
    if platform == "upload":
        if not recording:
            return []
        path = _owned_path(recording, uploads_root)
        if path.parent != uploads_root.absolute() or path.stem != job_id or path.suffix.lower() not in UPLOAD_SUFFIXES:
            raise StorageError(409, "The upload is outside its job's storage path.")
        return [path]

    folder = _owned_path(_job_folder(recordings_root, job_id), recordings_root)
    files = set()
    if recording:
        path = _owned_path(recording, folder)
        if path.parent != folder or not CAPTURE_FILE.fullmatch(path.name):
            raise StorageError(409, "The recording is outside its job's storage path.")
        files.add(path)
    if folder.is_dir():
        for candidate in folder.iterdir():
            if CAPTURE_FILE.fullmatch(candidate.name) and not candidate.is_symlink() and candidate.is_file():
                files.add(candidate)
    return sorted(files)


def recording_size(job, uploads_root: Path, recordings_root: Path) -> int:
    """Return the bytes of an owned, terminal recording shown in the job library."""
    if job["status"] not in TERMINAL_STATUSES:
        return 0
    try:
        return sum(_regular_size(path) for path in _recording_files(job, uploads_root, recordings_root))
    except (StorageError, OSError):
        return 0


def delete_recording(connect, uploads_root: Path, recordings_root: Path, job_id: str,
                     *, capture_active=None, only_with_clips: bool = False) -> dict:
    """Delete the source or partial segments without changing job history or exports."""
    try:
        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,platform,status,recording FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise StorageError(404, "Job not found.")
            job = dict(zip(("id", "platform", "status", "recording"), row))
            if only_with_clips:
                exports = db.execute("SELECT path,edited_path FROM clips WHERE job_id=?", (job_id,))
                if job["status"] != "done" or not any(
                    value and Path(value).is_file() for row in exports for value in row
                ):
                    return {"ok": True, "job_id": job_id, "bytes_freed": 0}
            if job["status"] not in TERMINAL_STATUSES or (capture_active and capture_active(job_id)):
                raise StorageError(409, "Wait for this job to finish before removing the recording.")
            files = set(_recording_files(job, uploads_root, recordings_root))
            if files and any(
                status not in TERMINAL_STATUSES and _reference(recording) in files
                for recording, status in db.execute(
                    "SELECT recording,status FROM jobs WHERE id!=? AND recording!=''", (job_id,)
                )
            ):
                raise StorageError(409, "The recording is currently used by another job.")
            root = uploads_root if job["platform"] == "upload" else recordings_root
            freed = sum(_remove_file(path, root) for path in sorted(files))
            db.execute("UPDATE jobs SET recording='' WHERE id=?", (job_id,))
    except OSError as exc:
        raise StorageError(500, "The recording could not be removed from storage. Try again.") from exc
    return {"ok": True, "job_id": job_id, "bytes_freed": freed}
