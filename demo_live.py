"""Local accelerated livestream demo from a previously authorized upload.

Never connects to YouTube, Twitch, Google Gemini or third-party streams.
Replays short chunks through the same v1.7 incremental window processor.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from live_engine import watch_closed_segments, render_live_window


def run_demo(app, job_id: str, source: Path, creator: str) -> None:
    """Create a playable live Short while a synthetic recording is still ongoing."""
    finished = threading.Event()
    first_clip = threading.Event()
    stopper = app.cancel_event_for(job_id)
    errors: list[str] = []
    found = [0]
    proc = None
    observer = None
    try:
        app.check_not_cancelled(job_id)
        with tempfile.TemporaryDirectory(prefix="momentraid-demo-live-") as workspace:
            root = Path(workspace)
            prepared = root / "prepared"
            published = root / "published"
            prepared.mkdir()
            published.mkdir()
            # Stage a small, intentionally low-resolution replay so a laptop or
            # small Codespace does not spend ages transcoding a long recording.
            cmd = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-t", "56", "-i", str(source), "-map", "0:v:0", "-map", "0:a?",
                "-vf", "fps=12,scale=480:-2", "-c:v", "libx264",
                "-preset", "ultrafast", "-crf", "30", "-pix_fmt", "yuv420p",
                "-force_key_frames", "expr:gte(t,n_forced*8)",
                "-c:a", "aac", "-b:a", "64k", "-f", "segment",
                "-segment_time", "8", "-reset_timestamps", "1",
                str(prepared / "part_%04d.mkv"),
            ]
            proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
            app.register_recorder_process(job_id, proc)
            try:
                _, stderr = proc.communicate(timeout=150)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise RuntimeError("Demo preparation exceeded the time limit")
            app.check_not_cancelled(job_id)
            if proc.returncode:
                raise RuntimeError("Could not prepare demo recording: " + stderr.decode(errors="replace")[-300:])
            parts = sorted(prepared.glob("part_*.mkv"))
            if len(parts) < 5:
                raise RuntimeError("Demo needs at least five short recording chunks. Upload a gameplay video of 40 seconds or more.")

            def on_clip(item):
                if app.save_clip_if_running(job_id, item):
                    found[0] += 1
                    first_clip.set()

            def on_window(files, primary_count, index, offset):
                app.check_not_cancelled(job_id)
                render_live_window(files, primary_count, index, offset,
                                   app.CLIPS / job_id, creator, ai_key="",
                                   subtitles=False, on_clip=on_clip)

            observer = threading.Thread(
                target=watch_closed_segments,
                args=(published, finished, on_window),
                kwargs={"stop": stopper, "interval": 0.2,
                        "on_error": errors.append, "primary_size": 1,
                        "lookahead": 0, "lookbehind": 0},
                daemon=True,
                name=f"demo-live-observer-{job_id}",
            )
            observer.start()
            for i, part in enumerate(parts):
                app.check_not_cancelled(job_id)
                shutil.copyfile(part, published / part.name)
                # The second file closes the first segment so editing can begin.
                if i == 1:
                    first_clip.wait(timeout=75)
                if stopper.wait(0.5):
                    app.check_not_cancelled(job_id)
            finished.set()
            observer.join(timeout=180)
            app.check_not_cancelled(job_id)
            if observer.is_alive():
                raise RuntimeError("Demo highlight worker exceeded the time limit")
            if not found[0]:
                raise RuntimeError("No demo clip was produced. " + (errors[0][:250] if errors else "See Codespaces terminal."))
            app.modify("UPDATE jobs SET status='done',ended=? WHERE id=? AND status NOT IN ('stopping','cancelled')",
                       (app.utcnow(), job_id))
    except Exception as exc:
        if app.cancelled(job_id):
            app.finish_stopped_job(job_id)
        else:
            app.modify("UPDATE jobs SET status='failed',ended=?,error=? WHERE id=?",
                       (app.utcnow(), str(exc)[:500], job_id))
    finally:
        finished.set()
        if proc is not None and proc.poll() is None:
            proc.terminate()
        with app.control_lock:
            app.recorder_processes.pop(job_id, None)
        if app.cancelled(job_id):
            app.finish_stopped_job(job_id)
