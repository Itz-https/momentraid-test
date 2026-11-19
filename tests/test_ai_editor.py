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
    import subprocess
    import ai_editor
    src = tmp_path / "game.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=15:duration=12",
        "-f", "lavfi", "-i", "sine=frequency=650:sample_rate=8000:duration=12",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src)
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
    out_dir = tmp_path / "output"
    result = ai_editor.make_ai_story_reel(src, out_dir, "TEST", "MOCK_KEY", analyzer=fake_analyzer)
    assert len(result) == 1
    assert (out_dir / "ai_story_reel.mp4").stat().st_size > 10000
    manifest = json.loads((out_dir / "cut_list.json").read_text())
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

class FakeHTTPError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(f"{code} {message}")


class ModelWithTransientOverload:
    def __init__(self):
        self.calls = []
    def generate_content(self, **kw):
        self.calls.append(kw['model'])
        if kw['model'] == 'gemini-3.6-flash':
            raise FakeHTTPError(503, 'UNAVAILABLE: high demand')
        return SimpleNamespace(text=json.dumps({'moments': [
            {'start': 2, 'climax': 8, 'payoff_end': 10, 'reason': 'Completed event'}
        ]}))


def test_503_falls_back_without_reupload(tmp_path):
    source=tmp_path/'game.mp4'
    source.write_bytes(b'fake-video')
    files = MockFiles()
    models = ModelWithTransientOverload()
    client = SimpleNamespace(files=files, models=models)
    result = analyze_with_gemini(source, 20, 'NOT_REAL', client=client, retry_sleep=lambda x: None)
    assert models.calls == ['gemini-3.6-flash', 'gemini-3.5-flash-lite']
    assert result[0]['ai_model']=='gemini-3.5-flash-lite'
    assert files.uploaded and files.deleted


def test_400_does_not_retry_and_always_deletes(tmp_path):
    source=tmp_path/'game.mp4';source.write_bytes(b'fake-video')
    files = MockFiles()
    class Models:
        def __init__(self):self.calls=[]
        def generate_content(self,**kw):
            self.calls.append(kw['model'])
            raise FakeHTTPError(400,'invalid video')
    models=Models()
    with pytest.raises(ProcessingError,match='400'):
        analyze_with_gemini(source,20,'NOT_REAL',client=SimpleNamespace(files=files,models=models),retry_sleep=lambda x:None)
    assert models.calls == ['gemini-3.6-flash']
    assert files.deleted


def test_both_overloaded_explains_retry_and_keeps_secret(tmp_path):
    source=tmp_path/'game.mp4';source.write_bytes(b'fake-video')
    files=MockFiles()
    class Models:
        def generate_content(self,**kw):
            raise FakeHTTPError(503,'UNAVAILABLE: key=SHOULD_NOT_LEAK')
    with pytest.raises(ProcessingError,match='Retry AI later') as err:
        analyze_with_gemini(source,20,'SHOULD_NOT_LEAK',client=SimpleNamespace(files=files,models=Models()),retry_sleep=lambda x:None)
    assert files.deleted
    assert 'SHOULD_NOT_LEAK' not in str(err.value)

def test_504_deadline_exceeded_tries_backup_model_once_without_reupload(tmp_path):
    """Regression: a video inference timeout must not skip the existing fallback."""
    source = tmp_path / "game.mp4"
    source.write_bytes(b"fake-video")
    files = MockFiles()

    class Models:
        def __init__(self):
            self.calls = []
        def generate_content(self, **kw):
            self.calls.append(kw["model"])
            if kw["model"] == "gemini-3.6-flash":
                raise FakeHTTPError(504, "DEADLINE_EXCEEDED: Deadline expired")
            return SimpleNamespace(text=json.dumps({"moments": [
                {"start": 2, "climax": 8, "payoff_end": 10, "score": .9}
            ]}))

    models = Models()
    result = analyze_with_gemini(
        source, 20, "FAKE_KEY", client=SimpleNamespace(files=files, models=models),
        retry_sleep=lambda seconds: None,
    )
    assert models.calls == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert result[0]["ai_model"] == "gemini-3.5-flash-lite"
    assert files.uploaded and files.deleted


def test_two_504_timeouts_explain_failure_and_clean_uploaded_reference(tmp_path):
    source = tmp_path / "game.mp4"
    source.write_bytes(b"fake-video")
    files = MockFiles()

    class Models:
        def __init__(self):
            self.calls = []
        def generate_content(self, **kw):
            self.calls.append(kw["model"])
            raise FakeHTTPError(504, "DEADLINE_EXCEEDED: secret=DO_NOT_LEAK")

    models = Models()
    with pytest.raises(ProcessingError, match="Retry AI later") as err:
        analyze_with_gemini(
            source, 20, "DO_NOT_LEAK",
            client=SimpleNamespace(files=files, models=models),
            retry_sleep=lambda seconds: None,
        )
    assert models.calls == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert files.deleted
    assert "DO_NOT_LEAK" not in str(err.value)


def test_429_quota_failure_does_not_switch_models(tmp_path):
    source = tmp_path / "game.mp4"
    source.write_bytes(b"fake-video")
    files = MockFiles()

    class Models:
        def __init__(self):
            self.calls = []
        def generate_content(self, **kw):
            self.calls.append(kw["model"])
            raise FakeHTTPError(429, "RESOURCE_EXHAUSTED")

    models = Models()
    with pytest.raises(ProcessingError, match="429"):
        analyze_with_gemini(
            source, 20, "FAKE_KEY",
            client=SimpleNamespace(files=files, models=models),
            retry_sleep=lambda seconds: None,
        )
    assert models.calls == ["gemini-3.6-flash"]
    assert files.deleted
