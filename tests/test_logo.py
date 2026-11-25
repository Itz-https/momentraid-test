import io
import subprocess

import pytest
from PIL import Image

import logo
from engine import ProcessingError


def red_png(size=(100, 60)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (255, 0, 0)).save(buffer, "PNG")
    return buffer.getvalue()


def test_upload_is_kept_as_a_small_png_and_bad_files_are_refused(tmp_path):
    big = io.BytesIO()
    Image.new("RGB", (2000, 1000), (0, 0, 255)).save(big, "JPEG")
    dest = tmp_path / "logo.png"
    logo.save_upload(big.getvalue(), dest)
    assert max(Image.open(dest).size) == 800
    for bad in (b"not an image", b"x" * (logo.MAX_BYTES + 1)):
        with pytest.raises(ProcessingError):
            logo.save_upload(bad, tmp_path / "bad.png")


def test_circle_makes_the_corners_transparent_and_square_keeps_them(tmp_path):
    source = tmp_path / "logo.png"
    logo.save_upload(red_png((80, 80)), source)
    assert logo.shaped(source, "circle").getpixel((0, 0))[3] == 0
    assert logo.shaped(source, "circle").getpixel((40, 40))[3] == 255
    assert logo.shaped(source, "square").getpixel((0, 0))[3] == 255
    assert logo.shaped(source, "square", opacity=.5).getpixel((40, 40))[3] == 128


def test_render_puts_the_logo_where_asked_and_leaves_the_rest(tmp_path):
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=360x640:r=10:d=1",
                    "-f", "lavfi", "-i", "sine=d=1", "-shortest", "-pix_fmt", "yuv420p", str(clip)], check=True)
    source = tmp_path / "logo.png"
    logo.save_upload(red_png((100, 100)), source)
    out = tmp_path / "out.mp4"
    logo.render(clip, out, source, {"x": .5, "y": .25, "size": .3, "opacity": 1, "shape": "square"})
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(out), "-frames:v", "1", str(tmp_path / "f.png")], check=True)
    frame = Image.open(tmp_path / "f.png").convert("RGB")
    assert frame.getpixel((180, 160))[0] > 200  # logo centre: x .5 of 360, y .25 of 640
    assert max(frame.getpixel((20, 600))) < 30  # elsewhere untouched
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type",
                            "-of", "csv=p=0", str(out)], capture_output=True, text=True).stdout
    assert "audio" in probe  # sound kept
