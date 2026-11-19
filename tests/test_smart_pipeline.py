"""Offline unit/integration tests for AI candidate-first long-video path.

No live Gemini API calls, tokens or network required.
"""
import subprocess

import pytest

from engine import ProcessingError, ffprobe_duration
from smart_pipeline import (analyze_long_video, build_preview, choose_candidate_windows,
                            remap_events)


def _make_owned_test_video(path):
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=320x180:rate=8:duration=29", "-f", "lavfi",
        "-i", "sine=frequency=440:sample_rate=16000:duration=29",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(path)], check=True, timeout=40)


def test_candidate_windows_cover_nonadjacent_audio_events():
    audio = [0.005]*1800
    for t in (100, 800, 1550):
        audio[t:t+35] = [0.85]*35
    candidates = choose_candidate_windows(audio, [], 1800, count=3, length=130)
    assert len(candidates)==3
    assert candidates==sorted(candidates, key=lambda c:c['start'])
    assert candidates[-1]['start'] > 1000
    assert all(c['duration']==130 for c in candidates)


def test_cuts_stay_in_one_excerpt_and_preserve_end():
    mapping = [{"preview_start":0, "preview_end":20, "source_start":100},
               {"preview_start":22, "preview_end":42, "source_start":500}]
    correct = {"start":23, "duration":12, "climax":29,
               "payoff_end":33, "score":0.9, "reason":"Complete sequence"}
    cut = remap_events([correct], mapping, duration=2000)[0]
    assert cut['start']==501
    assert cut['payoff_end']==511
    assert cut['start']+cut['duration']>=cut['payoff_end']
    crossing = {"start":16, "duration":12, "climax":18,
                "payoff_end":24, "score":0.8}
    with pytest.raises(ProcessingError):
        remap_events([crossing], mapping, duration=2000)


def test_actual_compact_video_playable_and_source_times_preserved(tmp_path):
    source=tmp_path/'own.mp4'
    _make_owned_test_video(source)
    preview, mapping = build_preview(source,
        [{"start":0, "duration":11, "rank":0.8},
         {"start":16,"duration":11,"rank":0.7}],tmp_path/'preview')
    assert preview.stat().st_size>25000
    assert 23 < ffprobe_duration(preview) < 26
    assert mapping[1]['preview_start']>=mapping[0]['preview_end']+1.5
    result=subprocess.run(["ffmpeg", "-v", "error", "-i", str(preview),
                            "-f", "null", "-"], capture_output=True,
                           text=True, timeout=30)
    assert result.returncode==0, result.stderr


def test_ai_receives_only_preview_not_full_original(tmp_path, monkeypatch):
    import smart_pipeline
    source=tmp_path/'own.mp4'
    _make_owned_test_video(source)
    monkeypatch.setattr(smart_pipeline, 'energy_curve', lambda video:[.2]*29)
    monkeypatch.setattr(smart_pipeline, 'coarse_motion', lambda video,duration:[.3]*29)
    monkeypatch.setattr(smart_pipeline, 'choose_candidate_windows',
                        lambda audio,motion,duration:[{"start":12,"duration":12,"rank":.8}])
    seen=[]
    def fake_ai(video, duration, key):
        assert video != source
        assert video.is_file()
        assert 11<=duration<=13
        assert key=='FAKE_KEY'
        return [{"start":1,"duration":10,"climax":6,"payoff_end":9,"score":.9}]
    events=analyze_long_video(source,29,'FAKE_KEY',analyzer=fake_ai,
                              on_progress=seen.append)
    assert seen == ['scanning','analyzing']
    assert events[0]['start']==13
    assert events[0]['payoff_end']==21


def test_rare_short_peak_is_not_dropped_in_hours_of_quiet():
    from smart_pipeline import candidate_scores
    audio=[.002]*7200
    audio[3600:3603]=[.9]*3
    scores=candidate_scores(audio, [], 7200)
    assert float(max(scores[3599:3605])) > .5
    assert float(max(scores[:100])) < .01