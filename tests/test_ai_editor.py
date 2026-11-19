import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from ai_editor import choose_complete_events, analyze_with_gemini, ProcessingError


def test_complete_ace_is_not_cut_early():
    story = {"moments": [{"start": 15, "climax": 47, "payoff_end": 53,
                         "score": .99, "reason": "Five kills and ACE confirmation"}]}
    cuts = choose_complete_events(story, duration=75)
    assert cuts[0]["start"] <= 15
    assert cuts[0]["start"] + cuts[0]["duration"] >= 60  # +7 seconds of payoff
    assert cuts[0]["climax"] == 47


def test_incomplete_event_is_rejected():
    story = {"moments": [{"start": 15, "climax": 40, "payoff_end": 40.2}]}
    with pytest.raises(ProcessingError):
        choose_complete_events(story, duration=60)


def test_overlapping_events_are_merged():
    story = {"moments": [
        {"start": 10, "climax": 20, "payoff_end": 23, "score": .8},
        {"start": 21, "climax": 39, "payoff_end": 44, "score": .9},
    ]}
    cuts = choose_complete_events(story, duration=90)
    assert len(cuts) == 1
    assert cuts[0]["start"] + cuts[0]["duration"] >= 51


def test_invalid_times_are_not_hallucinated():
    story = {"moments": [{"start": -5, "climax": 10, "payoff_end": 11},
                         {"start": 20, "climax": 40, "payoff_end": 120}]}
    with pytest.raises(ProcessingError):
        choose_complete_events(story, duration=60)


class MockFiles:
    def __init__(self):
        self.uploaded = False
        self.deleted = False
    def upload(self, *, file):
        self.uploaded = True
        return SimpleNamespace(name="files/fake", state=SimpleNamespace(name="ACTIVE"))
    def delete(self, *, name):
        assert name == "files/fake"
        self.deleted = True


class MockModels:
    def generate_content(self, **kw):
        assert kw["model"] == "gemini-3.6-flash"
        return SimpleNamespace(text=json.dumps({"moments": [{
            "start": 8, "climax": 20, "payoff_end": 26, "score": .95, "reason": "A complete event"
        }]}))


def test_mock_ai_video_analysis_deletes_uploaded_file(tmp_path):
    source = tmp_path / "test.mp4"
    source.write_bytes(b"stub")
    client = SimpleNamespace(files=MockFiles(), models=MockModels())
    clips = analyze_with_gemini(source, 40, "FAKE_KEY", client=client)
    assert len(clips) == 1
    assert clips[0]["climax"] == 20
    assert client.files.uploaded and client.files.deleted


def test_missing_key_does_not_upload(tmp_path):
    src = tmp_path / "test.mp4"
    src.write_bytes(b"stub")
    client = SimpleNamespace(files=MockFiles(), models=MockModels())
    with pytest.raises(ProcessingError):
        analyze_with_gemini(src, 20, "", client=client)
    assert not client.files.uploaded

def test_ai_reel_renders_complete_event_to_file(tmp_path, monkeypatch):
    """Offline integration: fake the AI answer, render real MP4 cuts and stitch them."""
    import subprocess
    import ai_editor
    source = tmp_path / "game.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=15:duration=12",
        "-f", "lavfi", "-i", "sine=frequency=650:sample_rate=8000:duration=12",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(source)
    ], check=True, timeout=40)
    monkeypatch.setattr(ai_editor, "ffprobe_duration", lambda video: 12.0)
    def fake_analyzer(source, duration, api_key):
        return choose_complete_events({"moments": [
            {"start": 2.0, "climax": 8.0, "payoff_end": 9.0, "score": .9}
        ]}, 12.0)
    def tiny_render(source, destination, start, duration, *args, **kwargs):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y",
            "-ss", str(start), "-t", str(duration), "-i", str(source),
            "-vf", "scale=216:384", "-c:v", "libx264", "-preset", "veryfast",
            "-c:a", "aac", str(destination)], check=True, timeout=45)
    monkeypatch.setattr(ai_editor, "render_short", tiny_render)
    out = tmp_path / "output"
    result = ai_editor.make_ai_story_reel(source, out, "TEST", "MOCK_KEY", analyzer=fake_analyzer)
    assert len(result) == 1
    assert (out / "ai_story_reel.mp4").stat().st_size > 10000
    manifest = json.loads((out / "cut_list.json").read_text())
    assert manifest["type"] == "ai_story_reel"
    assert manifest["segments"][0]["start"] == 0
    assert manifest["segments"][0]["payoff_end"] == 9
    assert manifest["segments"][0]["start"] + manifest["segments"][0]["duration"] >= 9


def test_long_complete_ace_kept_whole_and_short_budget():
    moments = {"moments": [
        {"start": 5, "climax": 132, "payoff_end": 140, "score": .98},
        {"start": 165, "climax": 185, "payoff_end": 189, "score": .7},
    ]}
    chosen = choose_complete_events(moments, 220)
    assert len(chosen) == 1
    assert chosen[0]["start"] + chosen[0]["duration"] >= 147
    assert sum(x["duration"] for x in chosen) <= 179
