"""Integration tests for the offline automatic highlight-reel editor."""
import time
import uuid
import subprocess
from fastapi.testclient import TestClient
from app import app


def test_montage_from_chunk_upload(tmp_path):
    source = tmp_path / "small_gameplay.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12:duration=14",
        "-f", "lavfi", "-i", "sine=frequency=540:sample_rate=8000:duration=14",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-shortest", str(source)
    ], check=True, timeout=35)
    content=source.read_bytes()
    chunk_size=100000
    pieces=[content[i:i+chunk_size] for i in range(0,len(content),chunk_size)]
    token=uuid.uuid4().hex
    with TestClient(app) as client:
        for i, piece in enumerate(pieces):
            r=client.post("/api/upload/chunk",
                data={"session":token, "index":str(i), "total":str(len(pieces))},
                files={"chunk":("chunk.part",piece,"application/octet-stream")})
            assert r.status_code==200, r.text
        r=client.post("/api/upload/complete",data={
            "session":token, "total":str(len(pieces)), "filename":"sample.mp4",
            "rights":"true", "mode":"montage", "layout":"blur",
            "headline":"GAMING HIGHLIGHTS"
        })
        assert r.status_code==200, r.text
        job_id=r.json()["job_id"]
        deadline=time.monotonic()+80
        while time.monotonic()<deadline:
            overview=client.get("/api/overview").json()
            job=next(j for j in overview["jobs"] if j["id"]==job_id)
            if job["status"] in ("done","failed"):
                break
            time.sleep(.4)
        assert job["status"]=="done",job.get("error")
        clip=next(c for c in overview["clips"] if c["job_id"]==job_id)
        assert clip["montage"]==1
        assert client.get(f"/api/clips/{clip['id']}/video").status_code==200
        cut_list=client.get(f"/api/clips/{clip['id']}/cuts")
        assert cut_list.status_code==200
        assert b"segments" in cut_list.content


def test_chunk_upload_invalid_token_rejected():
    with TestClient(app) as client:
        bad=client.post("/api/upload/chunk",
            data={"session":"invalid-token","index":"0","total":"1"},
            files={"chunk":("x.part",b"hello","application/octet-stream")})
        assert bad.status_code==400


def test_montage_selection_has_multiple_cuts():
    from montage import select_montage_segments
    scores=[.01]*180
    for start in (14,55,98,150):
        scores[start:start+9]=[.95]*9
    chosen=select_montage_segments(scores,180,max_segments=5)
    assert len(chosen)>=4
    assert all(c["duration"]>=3 for c in chosen)
