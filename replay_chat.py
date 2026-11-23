"""Replay a saved chat log through the burst detector.

    python replay_chat.py data/recordings/<job>/chat.jsonl

Prints where clips WOULD be cut (video mm:ss) so you can check them against the
recording, then edit the constants at the top of chat_highlights.py and run again.
"""
from __future__ import annotations

import json
import sys

from chat_highlights import ChatReactions


def replay(lines) -> list:
    now = 0.0
    reactions = ChatReactions(lambda: now)
    for line in lines:
        row = json.loads(line)
        now = row["t"]
        reactions.observe(row["u"], row["m"], row["p"])
    return reactions.take_ready(0, finished=True)


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as log:
        for burst in replay(log):
            start = max(0, burst.at - 16)
            print(f"{int(start // 60):d}:{int(start % 60):02d}  score {burst.score:.2f}  {burst.viewers} viewers")
