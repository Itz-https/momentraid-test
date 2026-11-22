from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
import sqlite3

import pytest

import storage as media_storage
from storage import StorageError, delete_clip, delete_recording, recording_size


@pytest.fixture
def storage(tmp_path):
    database = tmp_path / "storage.sqlite3"
    clips = tmp_path / "clips"
    uploads = tmp_path / "uploads"
    recordings = tmp_path / "recordings"
    for folder in (clips, uploads, recordings):
        folder.mkdir()

    def connect():
        return sqlite3.connect(database)

    with closing(connect()) as db, db:
        db.execute("CREATE TABLE clips (id TEXT PRIMARY KEY, job_id TEXT, path TEXT, edited_path TEXT DEFAULT '')")
        db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, platform TEXT, status TEXT, recording TEXT)")
    return connect, clips, uploads, recordings


def insert_clip(connect, clip_id, job_id, clip):
    with closing(connect()) as db, db:
        db.execute("INSERT INTO clips (id,job_id,path) VALUES (?, ?, ?)", (clip_id, job_id, str(clip)))


def insert_job(connect, job_id, platform, status, recording=""):
    with closing(connect()) as db, db:
        db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?)", (job_id, platform, status, str(recording)))
    return {"id": job_id, "platform": platform, "status": status, "recording": str(recording)}


def test_delete_one_finished_clip_from_recording_job(storage):
    connect, clips, _, _ = storage
    insert_job(connect, "job", "twitch", "recording")
    folder = clips / "job" / "live_0000"
    folder.mkdir(parents=True)
    first = folder / "first.mp4"
    second = folder / "second.mp4"
    manifest = folder / "cut_list.json"
    for item in (first, second, manifest):
        item.write_bytes(b"clip")
    insert_clip(connect, "first", "job", first)
    insert_clip(connect, "second", "job", second)

    assert delete_clip(connect, clips, "first")["bytes_freed"] == 4
    assert not first.exists()
    assert second.is_file()
    assert manifest.is_file()
    assert delete_clip(connect, clips, "second")["bytes_freed"] == 8
    assert not second.exists()
    assert not manifest.exists()
    with pytest.raises(StorageError) as error:
        delete_clip(connect, clips, "first")
    assert error.value.status == 404


def test_delete_clip_rejects_outside_paths_and_symlinks(storage, tmp_path):
    connect, clips, _, _ = storage
    folder = clips / "job"
    folder.mkdir()
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"keep")
    link = folder / "alias.mp4"
    link.symlink_to(outside)
    other_job = clips / "unrelated"
    other_job.mkdir()
    foreign = other_job / "clip.mp4"
    foreign.write_bytes(b"keep")

    for index, path in enumerate((link, outside, foreign)):
        clip_id = f"invalid-{index}"
        insert_clip(connect, clip_id, "job", path)
        with pytest.raises(StorageError) as error:
            delete_clip(connect, clips, clip_id)
        assert error.value.status == 409
    assert outside.read_bytes() == foreign.read_bytes() == b"keep"
    assert link.is_symlink()


def test_lost_clip_can_be_removed_and_symlinked_cut_list_is_preserved(storage, tmp_path):
    connect, clips, _, _ = storage
    folder = clips / "job"
    folder.mkdir()
    manifest = folder / "cut_list.json"
    unrelated = tmp_path / "unrelated.json"
    unrelated.write_text("{}", encoding="utf-8")
    manifest.symlink_to(unrelated)
    insert_clip(connect, "missing", "job", folder / "lost.mp4")

    assert delete_clip(connect, clips, "missing")["bytes_freed"] == 0
    assert manifest.is_symlink()
    assert unrelated.read_text(encoding="utf-8") == "{}"


@pytest.mark.skipif(os.unlink not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"),
                    reason="Directory-anchored unlink is unavailable")
def test_delete_clip_cannot_follow_a_concurrently_swapped_directory(storage, tmp_path, monkeypatch):
    connect, clips, _, _ = storage
    folder = clips / "job"
    folder.mkdir()
    clip = folder / "short.mp4"
    clip.write_bytes(b"owned")
    insert_clip(connect, "clip", "job", clip)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    unrelated_clip = unrelated / clip.name
    unrelated_clip.write_bytes(b"keep")
    original_folder = clips / "before-swap"
    owned_path = media_storage._owned_path
    checks = 0

    def swap_after_validation(path, root):
        nonlocal checks
        verified = owned_path(path, root)
        if verified == clip:
            checks += 1
            if checks == 2:
                folder.rename(original_folder)
                folder.symlink_to(unrelated, target_is_directory=True)
        return verified

    monkeypatch.setattr(media_storage, "_owned_path", swap_after_validation)
    with pytest.raises(StorageError):
        delete_clip(connect, clips, "clip")
    assert unrelated_clip.read_bytes() == b"keep"
    assert (original_folder / clip.name).read_bytes() == b"owned"
    with closing(connect()) as db:
        assert db.execute("SELECT id FROM clips").fetchone() == ("clip",)


def test_delete_recording_preserves_exported_clips_and_serializes_retries(storage):
    connect, clips, uploads, recordings = storage
    upload = uploads / "job.mp4"
    upload.write_bytes(b"recording")
    job = insert_job(connect, "job", "upload", "done", upload)
    clip = clips / "job" / "short.mp4"
    clip.parent.mkdir()
    clip.write_bytes(b"keep")
    insert_clip(connect, "export", "job", clip)
    assert recording_size(job, uploads, recordings) == 9

    def delete():
        return delete_recording(connect, uploads, recordings, "job")["bytes_freed"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(delete)
        second = pool.submit(delete)
        assert sorted((first.result(), second.result())) == [0, 9]
    with closing(connect()) as db:
        assert db.execute("SELECT status,recording FROM jobs").fetchone() == ("done", "")
        assert db.execute("SELECT id FROM clips").fetchone() == ("export",)
    assert not upload.exists()
    assert clip.read_bytes() == b"keep"


def test_delete_partial_live_recording_removes_only_its_known_media(storage, tmp_path):
    connect, _, uploads, recordings = storage
    job = insert_job(connect, "live", "youtube", "failed")
    folder = recordings / "live"
    folder.mkdir()
    for name in ("part_0000.mkv", "part_0001.mkv", ".full_stream.partial.mkv"):
        (folder / name).write_bytes(b"media")
    outside = tmp_path / "protected.mkv"
    outside.write_bytes(b"protected")
    (folder / "part_0002.mkv").symlink_to(outside)
    (folder / "recorder.log").write_text("capture error", encoding="utf-8")
    (folder / "custom.mkv").write_bytes(b"unrelated")

    assert recording_size(job, uploads, recordings) == 15
    assert delete_recording(connect, uploads, recordings, "live")["bytes_freed"] == 15
    assert {path.name for path in folder.iterdir()} == {"part_0002.mkv", "recorder.log", "custom.mkv"}
    assert outside.read_bytes() == b"protected"


def test_delete_recording_rejects_active_borrowed_and_unowned_media(storage):
    connect, _, uploads, recordings = storage
    upload = uploads / "owner.mp4"
    upload.write_bytes(b"original")
    owner = insert_job(connect, "owner", "upload", "done", upload)
    active = insert_job(connect, "active", "upload", "processing", uploads / "active.mp4")
    insert_job(connect, "demo", "demo", "recording", upload)
    wrong = insert_job(connect, "wrong", "upload", "done", upload)
    assert recording_size(active, uploads, recordings) == 0
    assert recording_size(wrong, uploads, recordings) == 0

    for job_id in ("active", "owner", "wrong", "demo"):
        with pytest.raises(StorageError) as error:
            delete_recording(connect, uploads, recordings, job_id)
        assert error.value.status == 409
    with closing(connect()) as db, db:
        db.execute("UPDATE jobs SET status='done' WHERE id='demo'")
    with pytest.raises(StorageError) as error:
        delete_recording(connect, uploads, recordings, "demo")
    assert error.value.status == 409
    with pytest.raises(StorageError) as error:
        delete_recording(connect, uploads, recordings, "owner", capture_active=lambda job_id: job_id == "owner")
    assert error.value.status == 409
    assert recording_size(owner, uploads, recordings) == 8
    assert upload.read_bytes() == b"original"
