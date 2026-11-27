"""Find loud moments and big picture changes in a finished stream segment. Local and free: no AI, only ffmpeg and numpy."""
from __future__ import annotations

import subprocess
from pathlib import Path
from statistics import median

import numpy as np

_RATE = 8000
_FRAME = (64, 36)
_WARMUP = 30  # seconds of history needed before a spike counts
_HISTORY = 600
_GROUP = 10  # seconds: spikes this close together are one moment


def _spikes(values: list[float], history: list[float], floor: float, minimum: float, step: float) -> list[tuple[int, float]]:
    """Return (index, score) for values far above this stream's usual level. Needs `_WARMUP` seconds of history."""
    if len(history) < _WARMUP / step:
        return []
    usual = median(history)
    spread = max(1.4826 * median(abs(v - usual) for v in history), floor)
    found = []
    for index, value in enumerate(values):
        z = (value - usual) / spread
        if z >= 4 and value - usual >= minimum:
            if found and (index - found[-1][0]) * step < _GROUP:
                found[-1] = (found[-1][0], max(found[-1][1], min(1.0, z / 10)))  # same moment: keep its start, record its peak
            else:
                found.append((index, min(1.0, z / 10)))
    return found


def _loudness(source: Path) -> list[float]:
    """Loudness in dB for each second of the segment, smoothed over three seconds."""
    run = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-vn", "-map", "0:a:0", "-ac", "1",
                          "-ar", str(_RATE), "-f", "f32le", "pipe:1"], capture_output=True, timeout=90, check=True)
    audio = np.frombuffer(run.stdout, dtype="<f4")
    seconds = len(audio) // _RATE
    if seconds < 4:
        return []
    rms = np.sqrt(np.mean(audio[:seconds * _RATE].reshape(seconds, _RATE) ** 2, axis=1))
    db = 20 * np.log10(rms + 1e-6)
    return [float(x) for x in np.convolve(db, np.ones(3) / 3, mode="valid")]


def _motion(source: Path) -> tuple[list[float], list[float]]:
    """How much the picture changed between keyframes (cheap: only keyframes are decoded), and when."""
    run = subprocess.run(["ffmpeg", "-nostdin", "-v", "info", "-skip_frame", "nokey", "-i", str(source), "-an",
                          "-vf", f"scale={_FRAME[0]}:{_FRAME[1]},format=gray,showinfo", "-fps_mode", "passthrough",
                          "-f", "rawvideo", "pipe:1"], capture_output=True, timeout=90, check=True)
    times = [float(line.split("pts_time:")[1].split()[0]) for line in run.stderr.decode(errors="ignore").splitlines()
             if "pts_time:" in line]
    size = _FRAME[0] * _FRAME[1]
    count = len(run.stdout) // size
    if count < 2 or count != len(times):
        return [], []
    frames = np.frombuffer(run.stdout[:count * size], dtype=np.uint8).reshape(count, size).astype(np.float32)
    return [float(x) for x in np.abs(np.diff(frames, axis=0)).mean(axis=1) / 255], times[1:]


class MediaSignals:
    """Keeps a rolling picture of one stream's usual loudness and motion, and reports moments far above it."""

    def __init__(self) -> None:
        self._loud: list[float] = []
        self._move: list[float] = []

    def analyze(self, source: Path, offset: float, *, sound: bool = True, motion: bool = True) -> list[tuple[float, float, str]]:
        """Return (position in the stream, score 0-1, "sound" or "motion") for each spike in this segment."""
        found = []
        try:
            if sound:
                levels = _loudness(source)
                found += [(offset + i, score, "sound") for i, score in _spikes(levels, self._loud, 2.0, 8.0, 1.0)]
                self._loud = (self._loud + levels)[-_HISTORY:]
            if motion:
                changes, times = _motion(source)
                # A scene cut alone reads as a huge change, so a motion spike has to be big in absolute terms too.
                found += [(offset + times[i], score, "motion")
                          for i, score in _spikes(changes, self._move, .02, .15, 2.0)]
                self._move = (self._move + changes)[-_HISTORY // 2:]
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            pass  # A segment that cannot be read must not stop the recording or chat clips.
        return found
