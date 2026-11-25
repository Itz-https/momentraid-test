"""Logo / watermark: shape an uploaded image and stamp it onto a copy of a clip before upload."""
from __future__ import annotations

import io
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, UnidentifiedImageError

from engine import ProcessingError

MAX_BYTES = 5_000_000


def save_upload(data: bytes, dest: Path) -> None:
    """Keep the image as a transparent PNG no bigger than 800 px."""
    if len(data) > MAX_BYTES:
        raise ProcessingError("The image is too big. Use one under 5 MB.")
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > 36_000_000:
                raise ProcessingError("The image is too large. Use one under about 6000 × 6000 pixels.")
            image = image.convert("RGBA")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ProcessingError("That file is not a PNG, JPG or WebP image.") from None
    image.thumbnail((800, 800))
    image.save(dest, "PNG")


def shaped(path: Path, shape: str, width: int | None = None, opacity: float = 1.0) -> Image.Image:
    image = Image.open(path).convert("RGBA")
    if shape == "circle":  # centre square, then round it
        side = min(image.size)
        left, top = (image.width - side) // 2, (image.height - side) // 2
        image = image.crop((left, top, left + side, top + side))
    if shape != "square":
        scale = 4  # draw big, shrink: smooth edges
        mask = Image.new("L", (image.width * scale, image.height * scale), 0)
        box = (0, 0, mask.width - 1, mask.height - 1)
        if shape == "circle":
            ImageDraw.Draw(mask).ellipse(box, fill=255)
        else:
            ImageDraw.Draw(mask).rounded_rectangle(box, radius=min(mask.size) * 0.2, fill=255)
        mask = mask.resize(image.size, Image.LANCZOS)
        image.putalpha(ImageChops.multiply(image.getchannel("A"), mask))
    if width:
        image = image.resize((width, max(1, round(image.height * width / image.width))), Image.LANCZOS)
    if opacity < 1:
        image.putalpha(image.getchannel("A").point(lambda value: round(value * opacity)))
    return image


def _size(path: Path) -> tuple[int, int]:
    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                             "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=45)
    try:
        width, height = (int(part) for part in result.stdout.strip().split(",")[:2])
        return width, height
    except ValueError:
        raise ProcessingError("Could not read the clip's size to add your logo.") from None


def render(source: Path, dest: Path, logo: Path, settings: dict) -> None:
    """Write dest: source with the logo placed by its centre (x, y are fractions of the frame)."""
    width, height = _size(source)
    mark = shaped(logo, settings["shape"], min(width, max(16, round(width * settings["size"]))), settings["opacity"])
    if mark.height > height:
        mark = mark.resize((max(1, round(mark.width * height / mark.height)), height), Image.LANCZOS)
    x = min(max(round(width * settings["x"] - mark.width / 2), 0), width - mark.width)
    y = min(max(round(height * settings["y"] - mark.height / 2), 0), height - mark.height)
    with tempfile.TemporaryDirectory() as tmp:
        png = Path(tmp) / "logo.png"
        mark.save(png)
        try:
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-i", str(png), "-filter_complex",
                            f"[0:v][1:v]overlay={x}:{y}:format=auto,format=yuv420p[v]", "-map", "[v]", "-map", "0:a?",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "copy",
                            "-movflags", "+faststart", str(dest)], capture_output=True, timeout=600, check=True)
        except (OSError, subprocess.SubprocessError):
            raise ProcessingError("Could not add your logo to the video. Turn the logo off or try again.") from None
