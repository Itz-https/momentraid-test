"""Test closed-chunk observation and actual non-AI remux/render safely offline."""
import json
import subprocess
import threading
import time
from pathlib import Path

from live_engine import watch_closed_segments, closed_segments, render_live_window, _concat
from engine import ffprobe_duration


def generate_segment(folder, i, seconds=3):
    folder.mkdir(parents=True, exist_ok=True)
    path=folder/f"part_{i:04d}.mkv"
    subprocess.run(["ffmpeg","-nostdin","-hide_banner","-v","error","-y",
        "-f","lavfi","-i",f"testsrc2=size=160x90:rate=12:duration={seconds}",
        "-f","lavfi","-i",f"sine=frequency={300+i*50}:sample_rate=8000:duration={seconds}",
        "-c:v","libx264","-pix_fmt","yuv420p","-c:a","aac","-shortest",str(path)],check=True,timeout=25)
    return path


def test_only_closed_segments_are_scheduled(tmp_path):
    recordings=tmp_path/'recordings'
    for i in range(3):generate_segment(recordings,i)
    assert len(closed_segments(recordings,False)) == 2
    complete=threading.Event();seen=[]
    thread=threading.Thread(target=watch_closed_segments,args=(recordings,complete,
        lambda files,count,start,offset:seen.append((len(files),count,start,offset))),
        kwargs={'interval':.02},daemon=True)
    thread.start();time.sleep(.08)
    assert seen == []  # not enough closed chunks+lookahead
    generate_segment(recordings,3)
    # 0,1,2 now closed; 3 still open. This can generate first Shorts before end.
    deadline=time.monotonic()+3
    while not seen and time.monotonic()<deadline:time.sleep(.02)
    assert seen and seen[0][:3]==(3,2,0)
    complete.set();thread.join(timeout=6)
    assert not thread.is_alive()
    # Window beginning at segment 2 is processed after the stream ends.
    assert [s[2] for s in seen]==[0,2]
    assert seen[1][3] >= 2.8  # AI window includes previous chunk of buildup


def test_final_short_stream_can_finish_without_lookahead(tmp_path):
    recordings=tmp_path/'parts'
    generate_segment(recordings,0,3)
    complete=threading.Event();complete.set();seen=[]
    stats=watch_closed_segments(recordings,complete,
        lambda files,n,i,offset:seen.append((len(files),n,i,offset)))
    assert stats['processed_windows']==1
    assert seen==[(1,1,0,0.0)]


def test_remux_can_join_two_chunks_into_playable_video(tmp_path):
    recordings=tmp_path/"streamer's recording"
    parts=[generate_segment(recordings,i) for i in range(2)]
    target=tmp_path/'window.mp4'
    _concat(parts,target)
    assert target.exists() and 5.5<ffprobe_duration(target)<7.0


def test_offline_processing_starts_when_next_segment_opens(tmp_path):
    part = generate_segment(tmp_path, 0)
    (tmp_path / "part_0001.mkv").touch()
    finished = threading.Event()
    published = threading.Event()
    seen = []

    def on_window(files, count, start, offset):
        assert not finished.is_set()
        seen.append((files, count, start, offset))
        published.set()

    worker = threading.Thread(
        target=watch_closed_segments, args=(tmp_path, finished, on_window),
        kwargs={"interval": 0.01, "primary_size": 1, "lookahead": 0, "lookbehind": 0},
        daemon=True,
    )
    worker.start()
    try:
        assert published.wait(timeout=3), "The first closed segment was not dispatched during capture"
    finally:
        finished.set()
        worker.join(timeout=3)
    assert not worker.is_alive()
    assert seen == [([part], 1, 0, 0.0)]


def test_short_final_segment_has_one_motion_score_per_second():
    from montage import score_timeline

    motion = [0.1, 0.8, 0.2]
    scores = score_timeline([0.1, 0.2, 0.1], motion, 3)
    assert len(scores) == 3
    assert scores[1] > scores[0]


def test_offline_live_window_emits_clip_and_stream_times(tmp_path, monkeypatch):
    import live_engine
    parts=[generate_segment(tmp_path/'chunks',i+4,4) for i in range(2)]
    emitted=[]
    # Don't spend 20 seconds on a 720x1280 render in a unit test; verify
    # remux, trigger, manifest offset and callback using a tiny fake renderer.
    def fake_montage(source, folder, creator, **kwargs):
        folder.mkdir(parents=True,exist_ok=True)
        (folder/'highlight_montage.mp4').write_bytes(b'fake-video')
        (folder/'cut_list.json').write_text(json.dumps({'segments':[{'start':1.5,'duration':2}]}))
        return [{'path':str(folder/'highlight_montage.mp4'),'start':1.5,'length':2,'score':.7}]
    import montage
    monkeypatch.setattr(montage,'make_montage',fake_montage)
    made=render_live_window(parts,2,4,900,tmp_path/'clips','OWNER',on_clip=emitted.append)
    assert made and len(emitted)==1 and emitted[0]['start']==901.5
    data=json.loads((tmp_path/'clips'/'live_0004'/'cut_list.json').read_text())
    assert data['segments'][0]['stream_start']==901.5


def test_ai_filters_climaxes_from_future_lookahead(tmp_path, monkeypatch):
    import ai_editor
    parts=[generate_segment(tmp_path/'parts',i,3) for i in range(3)]
    seen=[]
    def fake_gemini(source,duration,key):
        assert duration>7
        return [{'start':0,'duration':5,'climax':2,'score':.9,'payoff_end':3},
                {'start':6,'duration':2,'climax':7,'score':.8,'payoff_end':8}]
    def fake_reel(source,folder,creator,key,*,analyzer,**kw):
        events=analyzer(source,ffprobe_duration(source),key)
        seen.extend(events)
        return []
    monkeypatch.setattr(ai_editor,'analyze_with_gemini',fake_gemini)
    monkeypatch.setattr(ai_editor,'make_ai_story_reel',fake_reel)
    made=render_live_window(parts,2,0,0,tmp_path/'clips','OWNER',ai_key='fake-key')
    assert not made and len(seen)==1 and seen[0]['climax']==2


def test_ai_lookbehind_recovers_event_start_without_repeating_old_climax(tmp_path, monkeypatch):
    import ai_editor
    parts=[generate_segment(tmp_path/'parts',i,3) for i in range(1,5)]
    accepted=[]
    def fake_gemini(source,duration,key):
        return [
            {'start':0,'duration':4,'climax':1,'score':.5,'payoff_end':2},
            {'start':2,'duration':6,'climax':4.5,'score':.9,'payoff_end':7.5},
            {'start':8,'duration':3,'climax':10.5,'score':.8,'payoff_end':11},
        ]
    def fake_reel(source,folder,creator,key,*,analyzer,**kw):
        accepted.extend(analyzer(source,ffprobe_duration(source),key))
        return []
    monkeypatch.setattr(ai_editor,'analyze_with_gemini',fake_gemini)
    monkeypatch.setattr(ai_editor,'make_ai_story_reel',fake_reel)
    made=render_live_window(parts,2,2,3,tmp_path/'clips','OWNER',ai_key='fake')
    assert not made
    # Prior chunk (start 1) is only context; the climax at 4.5 is in segment 2.
    assert len(accepted)==1 and accepted[0]['climax']==4.5
