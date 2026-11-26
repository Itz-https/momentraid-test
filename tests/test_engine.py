from pathlib import Path
import subprocess

import pytest

from engine import choose_highlights, ffprobe_duration, make_highlights, validate_facecam_crop
from app import parse_creator


def test_creator_parser():
    assert parse_creator("youtube", "https://youtube.com/@Game_Channel/live") == "@Game_Channel"
    assert parse_creator("twitch", "https://www.twitch.tv/SampleCreator") == "samplecreator"
    assert parse_creator("youtube", "UC" + "x" * 22) == "UC" + "x" * 22


def test_audio_scoring():
    energy = [.02] * 100 + [.7] * 25 + [.02] * 60 + [.9] * 25 + [.02] * 30
    result = choose_highlights(energy, 240, count=2)
    assert len(result) == 2
    assert abs(result[0][0] - result[1][0]) > 20
    assert result[0][2] > 0


def test_silent_fallback():
    result = choose_highlights([0.0]*75, 75, count=2)
    assert len(result) == 2


def test_video_render(tmp_path):
    sample = tmp_path / "sample.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=320x180:rate=15:duration=8", "-f", "lavfi",
        "-i", "sine=frequency=600:sample_rate=8000:duration=8", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(sample)],
        check=True, timeout=40)
    results = make_highlights(sample, tmp_path / "out", "TEST STREAM", count=1)
    assert len(results) == 1
    clip = Path(results[0]["path"])
    assert clip.exists() and clip.stat().st_size > 10_000
    assert ffprobe_duration(clip) > 1


def test_fill_screen_crop_and_custom_title(tmp_path):
    sample = tmp_path / "owned.mp4"
    result = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
       "-i", "testsrc2=size=320x180:rate=15:duration=4", "-f", "lavfi",
       "-i", "sine=frequency=440:sample_rate=8000:duration=4", "-c:v", "libx264",
       "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(sample)],
       capture_output=True, check=True, timeout=30)
    from engine import render_short
    output = tmp_path / "portrait.mp4"
    render_short(sample, output, 0, 3, creator="MY GAME", headline="WOW AMAZING CHASE",
                 layout="focus", focus=75)
    assert output.exists() and output.stat().st_size > 10000
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0", str(output)],
        capture_output=True, text=True, check=True)
    assert probe.stdout.strip() == "720,1280"
    assert 2.8 < ffprobe_duration(output) < 3.2


def test_invalid_layout_rejected(tmp_path):
    from engine import render_short
    import pytest
    with pytest.raises(ValueError):
        render_short(tmp_path / "missing.mp4", tmp_path / "not_created.mp4", 0, 4,
                     layout="notreal")

def test_auto_crop_end_to_end(tmp_path):
    from engine import render_short
    src=tmp_path / "action.mp4"
    subprocess.run(["ffmpeg","-nostdin","-v","error","-y","-f","lavfi",
       "-i","testsrc2=size=320x180:rate=15:duration=5","-c:v","libx264",
       "-pix_fmt","yuv420p",str(src)],check=True,timeout=30)
    dst=tmp_path / "auto.mp4"
    render_short(src,dst,0,3,layout="auto",headline="AUTO CROP TEST")
    assert dst.exists() and dst.stat().st_size > 10000
    probe=subprocess.run(["ffprobe","-v","error","-select_streams","v:0",
       "-show_entries","stream=width,height","-of","csv=p=0",str(dst)],
       capture_output=True,text=True,check=True)
    assert probe.stdout.strip()=="720,1280"


def rgb_frame(path):
    frame = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-frames:v", "1",
        "-c:v", "rawvideo", "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
    ], capture_output=True, check=True, timeout=30).stdout
    assert len(frame) == 720 * 1280 * 3
    return frame


def check_pixel(frame, x, y, expected):
    offset = (y * 720 + x) * 3
    actual = frame[offset:offset + 3]
    assert len(actual) == 3
    assert max(abs(channel - target) for channel, target in zip(actual, expected)) < 14


def test_split_layout_uses_selected_corner_and_keeps_gameplay(tmp_path):
    from engine import render_short

    source = tmp_path / "game-with-webcams.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "color=blue:s=320x180:r=15:d=1,"
        "drawbox=x=0:y=0:w=96:h=60:c=red:t=fill,"
        "drawbox=x=224:y=0:w=96:h=60:c=magenta:t=fill,"
        "drawbox=x=0:y=120:w=96:h=60:c=yellow:t=fill,"
        "drawbox=x=224:y=120:w=96:h=60:c=lime:t=fill",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
    ], check=True, timeout=30)

    corners = {
        "top-left": (255, 0, 0),
        "top-right": (255, 0, 255),
        "bottom-left": (255, 255, 0),
        "bottom-right": (0, 255, 0),
    }
    for corner, webcam_color in corners.items():
        output = tmp_path / f"{corner}.mp4"
        render_short(source, output, 0, 1, layout="split", facecam=corner)
        frame = rgb_frame(output)
        check_pixel(frame, 360, 240, webcam_color)
        check_pixel(frame, 360, 760, (0, 0, 255))
        check_pixel(frame, 40, 585, corners["top-left"])
        check_pixel(frame, 680, 935, corners["bottom-right"])


def test_split_layout_fits_entire_custom_facecam_crop(tmp_path):
    from engine import render_short

    source = tmp_path / "game-with-middle-webcam.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "color=blue:s=320x180:r=15:d=1,"
        "drawbox=x=96:y=36:w=48:h=90:c=lime:t=fill,"
        "drawbox=x=96:y=36:w=48:h=14:c=red:t=fill,"
        "drawbox=x=96:y=110:w=48:h=16:c=magenta:t=fill",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
    ], check=True, timeout=30)
    output = tmp_path / "selected-webcam.mp4"
    render_short(source, output, 0, 1, layout="split", facecam="bottom-right",
                 facecam_crop=(.3, .2, .15, .5))
    frame = rgb_frame(output)
    check_pixel(frame, 360, 160, (255, 0, 0))
    check_pixel(frame, 360, 290, (0, 255, 0))
    check_pixel(frame, 360, 457, (255, 0, 255))
    check_pixel(frame, 230, 290, (16, 16, 24))
    check_pixel(frame, 270, 740, (0, 255, 0))
    check_pixel(frame, 360, 760, (0, 0, 255))


@pytest.mark.parametrize("crop", [(.2, .3, 0, .4), (.8, .3, .3, .4),
                                 (.2, -.1, .3, .4), (float("nan"), 0, .3, .4),
                                 (False, .3, .3, .4), (.1, .2, .3)])
def test_facecam_crop_rejects_invalid_rectangles(crop):
    with pytest.raises(ValueError):
        validate_facecam_crop(crop)


def test_clip_does_not_freeze_when_video_starts_after_audio(tmp_path):
    import subprocess
    from engine import render_short
    audio, segment, clip = tmp_path / "a.m4a", tmp_path / "seg.mkv", tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=12", "-c:a", "aac", str(audio)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-itsoffset", "3", "-f", "lavfi", "-i", "testsrc=s=640x360:r=30:d=9",
                    "-i", str(audio), "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-c:a", "copy", str(segment)], check=True)
    render_short(segment, clip, 1, 6)  # asks to start 2 s before the first video frame
    frames = subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip), "-frames:v", "45", "-f", "framemd5", "-"],
                            capture_output=True, text=True, check=True).stdout
    hashes = [line.split(",")[-1].strip() for line in frames.splitlines() if not line.startswith("#")]
    assert len(set(hashes)) > 40  # a frozen start repeats the first frame dozens of times
