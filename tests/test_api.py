import subprocess
import time
from fastapi.testclient import TestClient
from app import app


def test_upload_end_to_end(tmp_path):
    sample = tmp_path / "owned.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=320x180:rate=15:duration=6", "-f", "lavfi",
        "-i", "sine=frequency=440:sample_rate=8000:duration=6", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(sample)],
        check=True, timeout=50)
    with TestClient(app) as client:
        response = client.post("/api/upload", files={"file": ("myvideo.mp4", sample.read_bytes(), "video/mp4")}, data={"rights": "true"})
        assert response.status_code == 200, response.text
        job_id = response.json()["job_id"]
        deadline = time.time() + 35
        while time.time() < deadline:
            data = client.get("/api/overview").json()
            job = next(j for j in data["jobs"] if j["id"] == job_id)
            if job["status"] in ("done", "failed"):
                break
            time.sleep(.35)
        assert job["status"] == "done", job.get("error")
        clip = next(c for c in data["clips"] if c["job_id"] == job_id)
        assert client.get(f"/api/clips/{clip['id']}/video").status_code == 200
        assert client.get(f"/api/clips/{clip['id']}/download").status_code == 200


def test_manual_interval_creates_selected_clip(tmp_path):
    sample = tmp_path / "manual.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=320x180:rate=15:duration=8", "-f", "lavfi",
        "-i", "sine=frequency=440:sample_rate=8000:duration=8", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(sample)],
        check=True, timeout=50)
    with TestClient(app) as client:
        result = client.post("/api/upload", files={"file": ("manual.mp4", sample.read_bytes(), "video/mp4")},
                             data={"rights": "true", "mode": "manual", "start": "2", "end": "6"})
        assert result.status_code == 200, result.text
        job_id = result.json()["job_id"]
        deadline = time.time() + 40
        while time.time() < deadline:
            overview = client.get("/api/overview").json()
            job = next(j for j in overview["jobs"] if j["id"] == job_id)
            if job["status"] in ("done", "failed"):
                break
            time.sleep(.35)
        assert job["status"] == "done", job.get("error")
        clip = next(c for c in overview["clips"] if c["job_id"] == job_id)
        assert clip["start"] == 2
        assert clip["duration"] == 4
        assert client.get(f"/api/clips/{clip['id']}/download").status_code == 200


def test_manual_rejects_times_outside_video(tmp_path):
    sample = tmp_path / "manual.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=160x90:rate=10:duration=6", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", str(sample)], check=True, timeout=30)
    with TestClient(app) as client:
        data={"rights": "true", "mode": "manual", "start": "2", "end": "14"}
        response=client.post("/api/upload", files={"file": ("manual.mp4", sample.read_bytes(), "video/mp4")}, data=data)
        assert response.status_code == 400


def test_invalid_editor_options_rejected():
    with TestClient(app) as client:
        sample = b"x" * 1100
        for options in ({"layout": "unknown"}, {"focus": "120"}, {"headline": "z" * 56}):
            data = {"rights": "true", "mode": "auto", **options}
            response = client.post("/api/upload", files={"file": ("test.mp4", sample, "video/mp4")}, data=data)
            assert response.status_code == 400, response.text