import json

from replay_chat import replay


def test_replay_finds_the_burst_in_a_saved_chat_log():
    rows = [{"t": 10 + i * 0.1, "u": f"u{i}", "m": "KEKW", "p": 48 + i * 0.1} for i in range(8)]
    rows += [{"t": 200, "u": "x", "m": "hello", "p": 238}]  # later quiet chat
    [burst] = replay(json.dumps(row) for row in rows)
    assert burst.viewers == 8 and 43 < burst.at < 45
