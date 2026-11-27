import subprocess

import pytest

from chat_highlights import ChatReactions
from media_signals import MediaSignals


def _clip(path, seconds_quiet, seconds_loud, shape):
    """Quiet low hum, then a loud tone; the picture is grey, then a hard flash when `shape` is 'flash'."""
    total = seconds_quiet + seconds_loud
    video = (f"color=c=gray:s=320x180:r=5:d={total},"
             + (f"geq=lum='if(gte(T,{seconds_quiet}),255,128)':cb=128:cr=128" if shape == "flash" else "null"))
    audio = (f"aevalsrc='if(gte(t,{seconds_quiet}),0.8*sin(2*PI*440*t),0.01*sin(2*PI*110*t))':s=16000:d={total}")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", video, "-f", "lavfi", "-i", audio,
                    "-c:v", "libx264", "-g", "5", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)], check=True)


def test_a_loud_moment_is_found_after_the_stream_has_a_normal_level(tmp_path):
    calm, loud = tmp_path / "calm.mp4", tmp_path / "loud.mp4"
    _clip(calm, 40, 0, "none")
    _clip(loud, 20, 10, "none")
    signals = MediaSignals()
    assert signals.analyze(calm, 0, motion=False) == []  # first segment only teaches what is normal
    found = signals.analyze(loud, 100, motion=False)
    assert [kind for _, _, kind in found] == ["sound"]
    assert 118 <= found[0][0] <= 121 and found[0][1] > .4


def test_a_big_picture_change_is_found(tmp_path):
    calm, flash = tmp_path / "calm.mp4", tmp_path / "flash.mp4"
    _clip(calm, 40, 0, "flash")
    _clip(flash, 20, 10, "flash")
    signals = MediaSignals()
    signals.analyze(calm, 0, sound=False)
    kinds = [kind for _, _, kind in signals.analyze(flash, 100, sound=False)]
    assert kinds == ["motion"]


def test_unreadable_segment_reports_nothing(tmp_path):
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    assert MediaSignals().analyze(broken, 0) == []


def test_signals_merge_with_chat_into_one_stronger_moment():
    reactions = ChatReactions(clock=lambda: 0)
    reactions.add_signal(100, .4, "sound")
    reactions.add_signal(110, .3, "motion")  # same moment: one clip, both reasons
    reactions.add_signal(300, .5, "sound")  # a different moment
    with reactions._lock:
        reactions._offer(105, 12, .5, "chat")
        queue = list(reactions._pending)
    assert [(burst.at, burst.kind) for burst in queue] == [(100, "sound+motion+chat"), (300, "sound")]
    assert queue[0].viewers == 12 and queue[0].score == pytest.approx(.7)  # best score .5 + .15 for each different signal that agrees
