"""Reframe an exported short and optionally burn in locally generated subtitles."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field, FiniteFloat, model_validator

from engine import ProcessingError, ffprobe_duration, run_clip_render


class SubtitleCue(BaseModel):
    start: FiniteFloat = Field(ge=0)
    end: FiniteFloat = Field(gt=0)
    text: str = Field(min_length=1, max_length=280)
    color: Literal["#ffffff", "#ffe066", "#67e8f9", "#f9a8d4", "#86efac"] = "#ffffff"

    @model_validator(mode="after")
    def valid_interval(self):
        if self.end <= self.start or not self.text.strip():
            raise ValueError("Each subtitle needs text and an end after its start.")
        return self


class ClipEdit(BaseModel):
    zoom: FiniteFloat = Field(default=1, ge=.6, le=2)
    x: FiniteFloat = Field(default=0, ge=-.5, le=.5)
    y: FiniteFloat = Field(default=0, ge=-.5, le=.5)
    subtitle_position: FiniteFloat = Field(default=.76, ge=.10, le=.90)
    subtitles: list[SubtitleCue] = Field(default_factory=list)

    def changes_video(self) -> bool:
        return bool(self.zoom != 1 or self.x or self.y or self.subtitles)


@lru_cache(maxsize=1)
def _whisper_model(cache: Path):
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise ProcessingError("Install the requirements to generate subtitles, then restart MomentRaid.") from exc
    try:
        return WhisperModel("tiny", device="cpu", compute_type="int8", cpu_threads=2, download_root=str(cache))
    except Exception as exc:
        raise ProcessingError("Could not load the Whisper model. The first use needs internet and free disk space.") from exc


def transcribe_clip(source: Path, cache: Path) -> list[SubtitleCue]:
    end_of_clip = ffprobe_duration(source)
    try:
        decoded = subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-map", "0:a:0",
            "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1",
        ], capture_output=True, timeout=45, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcessingError("Could not read the clip's audio. You can import an SRT file.") from exc
    if not decoded.stdout:
        return []
    audio = np.frombuffer(decoded.stdout, dtype="<f4")
    model = _whisper_model(cache)
    cues = []
    phrase = []
    start = end = 0.0
    try:
        segments, _ = model.transcribe(audio, beam_size=2, vad_filter=True, word_timestamps=True,
                                       condition_on_previous_text=False)
        for segment in segments:
            for word in segment.words or []:
                if not word.word.strip() or word.start >= end_of_clip:
                    continue
                if phrase and (len(phrase) >= 7 or word.end - start > 3 or word.start - end > .6):
                    cues.append(SubtitleCue(start=start, end=end, text="".join(phrase).strip()[:280]))
                    phrase.clear()
                if not phrase:
                    start = max(0.0, word.start)
                end = min(end_of_clip, max(start + .01, end if phrase else start, word.end))
                phrase.append(word.word)
        if phrase:
            cues.append(SubtitleCue(start=start, end=end, text="".join(phrase).strip()[:280]))
    except Exception as exc:
        raise ProcessingError("Could not transcribe the clip. Check that the clip has a playable audio track.") from exc
    return cues


def _ass_time(seconds: float) -> str:
    whole, fraction = divmod(round(seconds * 100), 100)
    hours, remaining = divmod(whole, 3600)
    minutes, seconds = divmod(remaining, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{fraction:02d}"


def _write_ass(path: Path, edit: ClipEdit) -> None:
    rows = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 720", "PlayResY: 1280",
        "ScaledBorderAndShadow: yes", "WrapStyle: 0", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        "Style: Subtitles,Arial,42,&H00FFFFFF,&H00FFFFFF,&H500A0A0C,&H500A0A0C,-1,0,0,0,100,100,0,0,3,7,0,5,54,54,28,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    position = round(edit.subtitle_position * 1280)
    for cue in edit.subtitles:
        # Treat text from the transcriber or an imported file as plain text.
        body = r"\N".join(cue.text.translate(str.maketrans({"\\": "＼", "{": "｛", "}": "｝"})).splitlines())
        start, end = _ass_time(cue.start), _ass_time(max(cue.end, cue.start + .01))
        # ASS color tags store the channels in blue, green, red order.
        color = cue.color[5:7] + cue.color[3:5] + cue.color[1:3]
        tags = fr"\an5\pos(360,{position})\1c&H{color}&"
        rows.append(f"Dialogue: 0,{start},{end},Subtitles,,0,0,0,,{{{tags}}}{body}")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def render_clip_edit(source: Path, destination: Path, edit: ClipEdit) -> None:
    if edit.subtitles:
        duration = ffprobe_duration(source)
        if any(cue.start >= duration or cue.end > duration + .1 for cue in edit.subtitles):
            raise ProcessingError("Subtitle timestamps must fit within the clip.")
    width, height = (2 * round(pixels * edit.zoom / 2) for pixels in (720, 1280))
    x = round((720 - width) / 2 + 720 * edit.x)
    y = round((1280 - height) / 2 + 1280 * edit.y)
    with TemporaryDirectory(prefix=".edit-", dir=destination.parent) as scratch:
        temp = Path(scratch)
        graph = (
            "[0:v]scale=720:1280,setsar=1,split[base][frame];"
            "[base]drawbox=c=0x101018:t=fill[background];"
            f"[frame]scale={width}:{height}:flags=lanczos[zoomed];"
            f"[background][zoomed]overlay=x={x}:y={y}"
        )
        if edit.subtitles:
            _write_ass(temp / "captions.ass", edit)
            graph += ",ass=captions.ass"
        output = temp / "clip.mp4"
        command = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-threads:v", "2",
            "-i", str(source.absolute()), "-filter_complex_threads", "2", "-filter_complex",
            graph + ",format=yuv420p[out]", "-map", "[out]", "-map", "0:a?",
            "-c:v", "libx264", "-threads:v", "2", "-preset", "veryfast", "-crf", "22", "-c:a", "copy",
            "-movflags", "+faststart", "-abort_on", "empty_output", str(output.absolute()),
        ]
        run_clip_render(command, output)
        output.replace(destination)
