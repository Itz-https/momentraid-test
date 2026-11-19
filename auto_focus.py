"""MomentRaid lightweight content-aware auto-framing.

Uses FFmpeg and NumPy already required by MomentRaid. This is *not* an object
detector or semantic AI: it estimates which horizontal portion contains
visually active content, and chooses one stable framing for a clip.
"""
from __future__ import annotations
import math
import subprocess
from pathlib import Path

import numpy as np

FRAME_W, FRAME_H = 160, 90


def auto_focus(source: Path, start: float, length: float) -> float:
    """Estimate crop focus (0=left, 50=center, 100=right).

    Sampling is bounded to keep long videos affordable to analyze. On failure
    it safely falls back to centered framing. No network or API keys needed.
    """
    try:
        dim = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(source)],
            capture_output=True, text=True, timeout=20, check=True
        ).stdout.strip().splitlines()[0].split(",")
        w, h = int(dim[0]), int(dim[1])
        # Portrait, square, or approximately 9:16 input needs little/no crop.
        if w <= 0 or h <= 0 or w / h <= 9 / 16 + 0.02:
            return 50.0
        sample_length = min(max(float(length), 1.0), 45.0)
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
             "-ss", str(max(0.0, start)), "-i", str(source),
             "-t", str(sample_length), "-an",
             "-vf", f"fps=1,scale={FRAME_W}:{FRAME_H}:flags=fast_bilinear,format=gray",
             "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
            capture_output=True, timeout=90
        )
        if proc.returncode:
            return 50.0
        n = len(proc.stdout) // (FRAME_W * FRAME_H)
        if n < 1:
            return 50.0
        frames = np.frombuffer(proc.stdout[:n * FRAME_W * FRAME_H], dtype=np.uint8)
        frames = frames.reshape(n, FRAME_H, FRAME_W).astype(np.float32)
        # Movement is useful for games; edge detail catches mostly-static action.
        movement = (np.abs(np.diff(frames, axis=0)).mean(axis=(0, 1))
                    if n > 1 else np.zeros(FRAME_W, dtype=np.float32))
        edges = np.abs(np.diff(frames, axis=2)).mean(axis=(0, 1))
        edges = np.pad(edges, (0, 1))
        # Normalize to avoid edge density overwhelming genuine motion.
        movement /= max(float(np.max(movement)), 0.001)
        edges /= max(float(np.max(edges)), 0.001)
        detail = 0.75 * movement + 0.25 * edges
        if float(np.max(detail)) < 0.01:
            return 50.0
        # The view after scaling to portrait displays 9:16 of original height.
        window = max(1, min(FRAME_W, round(FRAME_W * (9 / 16) / (w / h))))
        if window >= FRAME_W:
            return 50.0
        scores = np.convolve(detail, np.ones(window) / window, mode="valid")
        locations = np.arange(len(scores), dtype=np.float32)
        # Mild center preference to avoid following minor HUD activity.
        center = (len(scores) - 1) / 2.0
        preference = 1 - np.abs(locations - center) / max(center, 1)
        scores = scores + 0.15 * float(scores.max()) * preference
        best = int(np.argmax(scores))
        focus = 100.0 * best / (FRAME_W - window)
        return round(float(np.clip(focus, 0, 100)), 1)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError, OverflowError):
        return 50.0