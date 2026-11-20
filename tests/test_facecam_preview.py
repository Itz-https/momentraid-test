from contextlib import closing
from io import BytesIO
import shutil
import sqlite3
import subprocess

from PIL import Image
import pytest

from facecam_preview import PreviewError, channel_facecam_preview


@pytest.fixture
def library(tmp_path):
    database = tmp_path / "preview.sqlite"
    recordings = tmp_path / "recordings"
    recordings.mkdir()

    def connect():
        return sqlite3.connect(database)

    with closing(connect()) as db, db:
        db.execute("CREATE TABLE channels (id TEXT, platform TEXT, rights INTEGER)")
        db.execute("CREATE TABLE jobs (id TEXT, channel_id TEXT, platform TEXT, status TEXT, recording TEXT)")
        db.executemany("INSERT INTO channels VALUES (?, 'twitch', ?)", [("creator", 1), ("other", 1), ("unapproved", 0)])
    return connect, recordings


def add_job(connect, job_id, *, channel="creator", status="done", recording=""):
    with closing(connect()) as db, db:
        db.execute("INSERT INTO jobs VALUES (?, ?, 'twitch', ?, ?)", (job_id, channel, status, str(recording)))


def make_capture(destination, source="testsrc2=size=320x180:rate=12", seconds=5, sar="1"):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is required to generate a capture fixture")
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-t", str(seconds),
        "-vf", f"setsar={sar}", "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", str(destination),
    ], check=True, timeout=10)


def read_image(jpeg):
    with Image.open(BytesIO(jpeg)) as image:
        assert image.format == "JPEG"
        return image.copy()


def test_complete_capture_returns_five_distinct_bounded_frames(library):
    if not shutil.which("ffprobe"):
        pytest.skip("FFprobe is required to seek through a complete capture")
    connect, recordings = library
    recording = recordings / "capture" / "full_stream.mkv"
    make_capture(recording, "testsrc2=size=1280x720:rate=12")
    add_job(connect, "capture", recording=recording)

    frames = [channel_facecam_preview(connect, recordings, "creator", frame) for frame in range(5)]
    assert len(set(frames)) == 5
    assert all(read_image(frame).size == (960, 540) for frame in frames)


def test_preview_preserves_non_square_pixel_display_aspect(library):
    connect, recordings = library
    recording = recordings / "capture" / "full_stream.mkv"
    make_capture(recording, "testsrc2=size=400x300:rate=12", seconds=1, sar="2/1")
    add_job(connect, "capture", recording=recording)

    preview = read_image(channel_facecam_preview(connect, recordings, "creator"))
    assert preview.size == (400, 150)


def test_finalized_live_segment_takes_priority_over_writer_open_segment(library):
    connect, recordings = library
    folder = recordings / "live"
    make_capture(folder / "part_0000.mkv", "color=c=green:s=320x180:r=12", seconds=1)
    make_capture(folder / "part_0001.mkv", "color=c=red:s=320x180:r=12", seconds=1)
    add_job(connect, "live", status="recording")

    preview = read_image(channel_facecam_preview(connect, recordings, "creator"))
    red, green, blue = preview.getpixel((160, 90))
    assert green > red and green > blue


def test_first_live_segment_can_preview_before_it_closes(library):
    connect, recordings = library
    partial = recordings / "live" / "part_0000.mkv"
    make_capture(partial, seconds=0.8)
    add_job(connect, "live", status="recording")

    first = channel_facecam_preview(connect, recordings, "creator", 0)
    assert read_image(first).size == (320, 180)
    assert channel_facecam_preview(connect, recordings, "creator", 4) == first


def test_unknown_and_unapproved_creators_cannot_use_the_preview(library):
    connect, recordings = library
    for channel, frame, status in [("missing", 0, 404), ("unapproved", 0, 403), ("creator", 5, 400)]:
        with pytest.raises(PreviewError) as error:
            channel_facecam_preview(connect, recordings, channel, frame)
        assert error.value.status == status


def test_preview_ignores_other_jobs_and_external_symlinks(library, tmp_path):
    connect, recordings = library
    other_file = recordings / "other-job" / "full_stream.mkv"
    make_capture(other_file, seconds=1)
    add_job(connect, "other-job", channel="other", recording=other_file)
    foreign_folder = recordings / "wrong-path"
    foreign_folder.mkdir()
    add_job(connect, "wrong-path", recording=other_file)
    symlink_folder = recordings / "symlink-job"
    symlink_folder.symlink_to(other_file.parent, target_is_directory=True)
    add_job(connect, "symlink-job", recording=symlink_folder / "full_stream.mkv")
    external = tmp_path / "outside.mkv"
    external.write_bytes(other_file.read_bytes())
    (foreign_folder / "part_0000.mkv").symlink_to(external)
    (foreign_folder / "full_stream.mkv").symlink_to(external)
    add_job(connect, "nested-job", status="recording")
    outside_job = tmp_path / "full_stream.mkv"
    outside_job.write_bytes(other_file.read_bytes())
    add_job(connect, "../", recording=outside_job)

    with pytest.raises(PreviewError) as error:
        channel_facecam_preview(connect, recordings, "creator")
    assert error.value.status == 404
    assert read_image(channel_facecam_preview(connect, recordings, "other")).size == (320, 180)
