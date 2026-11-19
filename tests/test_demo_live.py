"""Accelerated live replay uses an existing authorized upload, never a random stream."""
import subprocess
import time
from pathlib import Path

from fastapi.testclient import TestClient
import app as service
import demo_live


def make_test_video(path: Path):
    subprocess.run([
        'ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'lavfi',
        '-i', 'testsrc2=size=160x90:rate=12:duration=43',
        '-f', 'lavfi', '-i', 'sine=frequency=450:sample_rate=8000:duration=43',
        '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac', '-shortest', str(path)
    ], check=True, timeout=55)


def test_live_demo_rejects_when_no_owned_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(service, 'DB_PATH', tmp_path / 'jobs.db')
    monkeypatch.setattr(service, 'UPLOADS', tmp_path / 'uploads')
    (tmp_path / 'uploads').mkdir()
    with TestClient(service.app) as client:
        result = client.post('/api/demo/live')
    assert result.status_code == 400
    assert 'upload' in result.json()['detail'].lower()


def test_demo_creates_clip_from_owned_upload(tmp_path, monkeypatch):
    uploads = tmp_path / 'uploads'
    uploads.mkdir()
    clips = tmp_path / 'clips'
    clips.mkdir()
    src = uploads / 'owned-video.mp4'
    make_test_video(src)
    monkeypatch.setattr(service, 'DB_PATH', tmp_path / 'jobs.db')
    monkeypatch.setattr(service, 'UPLOADS', uploads)
    monkeypatch.setattr(service, 'CLIPS', clips)

    # Existing v1.7 tests already verify the real FFmpeg montage renderer.
    # This test validates the API, writer, background worker and library output.
    def fake_renderer(files, count, index, offset, output_root, creator, *,
                      ai_key='', subtitles=False, on_clip=None):
        assert ai_key == ''  # Never send the user's sample to Gemini.
        assert len(files) >= count
        output = output_root / f'live_{index:04d}'
        output.mkdir(parents=True, exist_ok=True)
        dst = output / 'highlight_montage.mp4'
        dst.write_bytes(b'synthetic-test-clip')
        if on_clip:
            on_clip({'path': str(dst), 'start': offset, 'length': 8, 'score': 0.7})
        return True

    monkeypatch.setattr(demo_live, 'render_live_window', fake_renderer)
    with TestClient(service.app) as client:
        with service.connect() as db:
            db.execute("""INSERT INTO jobs(id,creator,platform,title,status,started,recording)
                          VALUES('owned-job','owner','upload','owned-video.mp4','done','NOW',?)""", (str(src),))
        response = client.post('/api/demo/live')
        assert response.status_code == 200, response.text
        job_id = response.json()['job_id']
        end = time.monotonic() + 45
        while time.monotonic() < end:
            job = service.select('SELECT status,error FROM jobs WHERE id=?', (job_id,))[0]
            if job['status'] in ('done', 'failed', 'cancelled'):
                break
            time.sleep(0.1)
        assert job['status'] == 'done', job.get('error')
        assert service.select('SELECT id FROM clips WHERE job_id=?', (job_id,))
        assert src.is_file()  # Never delete original footage.