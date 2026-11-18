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