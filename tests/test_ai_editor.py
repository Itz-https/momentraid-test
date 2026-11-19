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