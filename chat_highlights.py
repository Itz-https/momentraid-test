"""Detect bursts in live Twitch chat and cut the corresponding recording."""
from __future__ import annotations

import math
import re
import tempfile
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import BinaryIO, Callable, Iterator

from engine import ffprobe_duration, render_short

_REACTION = re.compile(
    r"😂|🤣|💀|😭|😱|🤯|\b(?:lo+l+|lma+o+|lmfao+|(?:ha){2,}h*a*|omegalul|lu+l+|"
    r"kek[wl]|pepelaugh|rofl|pog(?:gers|champ)?|omg+|holy|no[ -]way|what just happened|wtf+|"
    r"bro what|a+y+o+)\b",
    re.IGNORECASE,
)
def _word_pattern(words: str) -> re.Pattern | None:
    """Comma or line separated words and phrases, matched as whole words; at most 50, 30 characters each."""
    items = [item.strip() for item in re.split(r"[,\n]", words) if item.strip()][:50]
    items = [re.escape(item[:30]) for item in items]
    return re.compile(r"(?<!\w)(?:" + "|".join(items) + r")(?!\w)", re.IGNORECASE) if items else None


# Commands (!join, !discord) are bot traffic, not a reaction to the stream.
_COMMAND = re.compile(r"\s*!")
_CLIP_REQUEST = re.compile(r"\bclip\s+(?:it|that|this)\b", re.IGNORECASE)
_BUCKET_SECONDS = 2
_BURST_BUCKETS = 3
_BASELINE_BUCKETS = 12
_MIN_VIEWERS = 4
_MIN_CLIP_REQUESTS = 3
_Z = 3.0  # how many "normal wobbles" above usual counts as a burst
_REACTION_LAG = 4
_MIN_LENGTH = 25
_CLIP_LENGTH = 35
_LEAD_IN = 16


class CapturePosition:
    """The media offset FFmpeg has actually written, independent of network stalls."""
    def __init__(self):
        self.seconds: float | None = None

    def read(self, stream: BinaryIO) -> None:
        with stream:
            for line in stream:
                key, _, value = line.strip().partition(b"=")
                if key != b"out_time_us":
                    continue
                try:
                    timestamp = int(value) / 1_000_000
                except ValueError:
                    continue
                self.seconds = max(self.seconds or 0.0, timestamp)


@dataclass(frozen=True)
class ChatBurst:
    at: float
    viewers: int
    score: float = 0.0  # 0-1, how far above normal chat; lets clips be ranked
    kind: str = "chat"  # what spotted it: chat, sound, motion, or several joined with "+"


_REASONS = {"sound": "The stream got much louder than usual.", "motion": "The picture changed a lot."}


def _reason(burst: ChatBurst) -> str:
    kinds = burst.kind.split("+")
    return " ".join(
        f"{burst.viewers} different viewers reacted in six seconds of Twitch chat." if kind == "chat" else _REASONS[kind]
        for kind in kinds)


@dataclass
class ReactionBucket:
    viewers: set[str] = field(default_factory=set)
    clip_requests: set[str] = field(default_factory=set)
    position: float = 0


class ChatReactions:
    """Keep a short rolling window of distinct reactors and queue disjoint cuts."""
    def __init__(self, clock: Callable[[], float] = time.monotonic, words: str = "", anything: bool = False):
        self._clock = clock
        self._extra = _word_pattern(words)  # e.g. "rob, car, cops" for action games
        self._anything = anything  # every non-command message counts
        self._lock = threading.Lock()
        self._buckets: dict[int, ReactionBucket] = {}
        self._pending: deque[ChatBurst] = deque(maxlen=64)
        self._slot: int | None = None
        self._last_at = -math.inf
        self._connection = "connecting"
        self._detail = ""
        self._messages = 0
        self._matched = 0
        self._last_message: float | None = None
        self._video_clock = False
        self._recent_viewers = 0
        self._threshold = _MIN_VIEWERS

    def set_connection(self, state: str, detail: str = "") -> None:
        with self._lock:
            self._connection = state
            self._detail = detail

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self._connection, "detail": self._detail,
                "messages": self._messages, "reaction_messages": self._matched,
                "last_message_seconds": (int(self._clock() - self._last_message)
                                         if self._last_message is not None else None),
                "video_clock": self._video_clock, "viewers": self._recent_viewers,
                "required_viewers": self._threshold, "pending": len(self._pending),
            }

    def _offer(self, at: float, viewers: int, score: float, kind: str) -> None:
        """Queue a moment. One already queued within a clip length is the same moment: keep its start and peak, and
        raise its score when a different signal agrees. The caller holds the lock."""
        for index, old in enumerate(self._pending):
            if abs(old.at - at) < _CLIP_LENGTH:
                kinds = old.kind.split("+")
                if kind not in kinds:
                    kinds.append(kind)
                bonus = .15 if len(kinds) > len(old.kind.split("+")) else 0
                self._pending[index] = ChatBurst(old.at, max(old.viewers, viewers),
                                                 min(1.0, max(old.score, score) + bonus), "+".join(kinds))
                return
        if abs(at - self._last_at) < _CLIP_LENGTH:
            return  # that moment was already clipped
        queue = sorted([*self._pending, ChatBurst(at, viewers, score, kind)], key=lambda burst: burst.at)
        self._pending = deque(queue, maxlen=64)
        self._last_at = max(self._last_at, at)

    def add_signal(self, at: float, score: float, kind: str) -> None:
        with self._lock:
            self._offer(at, 0, score, kind)

    def _advance(self, slot: int) -> None:
        previous = self._slot
        if previous is None:
            self._slot = slot
            return
        if slot <= previous:
            return
        recent = [bucket for at, bucket in self._buckets.items() if previous - _BURST_BUCKETS < at <= previous]
        baseline = []
        for end in range(previous - _BURST_BUCKETS, previous - _BURST_BUCKETS - _BASELINE_BUCKETS, -_BURST_BUCKETS):
            window = [bucket.viewers for at, bucket in self._buckets.items() if end - _BURST_BUCKETS < at <= end]
            baseline.append(len(set().union(*window)))
        usual = median(baseline)
        # Chat is noisy: the wobble is at least sqrt(usual) (random arrivals) or the
        # observed spread (MAD), so a fixed 1.5x let normal noise through in mid-size chats.
        spread = max(math.sqrt(usual), 1.4826 * median(abs(x - usual) for x in baseline), 1.0)
        threshold = max(_MIN_VIEWERS, math.ceil(usual * 1.5), math.ceil(usual + _Z * spread + 1))
        viewers = len(set().union(*(bucket.viewers for bucket in recent)))
        requests = len(set().union(*(bucket.clip_requests for bucket in recent)))
        self._recent_viewers = viewers
        self._threshold = threshold
        if viewers >= threshold or requests >= _MIN_CLIP_REQUESTS:
            position = max(bucket.position for bucket in recent)
            at = max(0.0, position - _REACTION_LAG)
            score = min(1.0, max((viewers - usual) / spread / 10, requests / 6))
            self._offer(at, viewers, score, "chat")
        oldest = slot - _BURST_BUCKETS - _BASELINE_BUCKETS
        self._buckets = {at: bucket for at, bucket in self._buckets.items() if at > oldest}
        self._slot = slot

    def observe(self, user_id: str, message: str, position: float | None) -> None:
        clip_requested = bool(_CLIP_REQUEST.search(message))
        reaction = (clip_requested or self._anything or bool(_REACTION.search(message))
                    or bool(self._extra and self._extra.search(message)))
        reaction &= not _COMMAND.match(message)
        now = self._clock()
        with self._lock:
            self._messages += 1
            self._matched += int(reaction)
            self._last_message = now
            self._video_clock |= position is not None
            slot = int(now // _BUCKET_SECONDS)
            self._advance(slot)
            if position is None or not reaction:
                return
            bucket = self._buckets.setdefault(slot, ReactionBucket())
            if len(bucket.viewers) < 5000 or user_id in bucket.viewers:
                bucket.viewers.add(user_id)
                if clip_requested:
                    bucket.clip_requests.add(user_id)
            bucket.position = max(bucket.position, position)

    def take_ready(self, end: float, *, finished: bool) -> list[ChatBurst]:
        with self._lock:
            slot = int(self._clock() // _BUCKET_SECONDS)
            self._advance(max(slot, (self._slot or 0) + 1) if finished else slot)
            ready = []
            while self._pending:
                peak = self._pending[0]
                if not finished and max(0, peak.at - _LEAD_IN) + _CLIP_LENGTH > end:
                    break
                ready.append(self._pending.popleft())
            return ready

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._pending.clear()
            self._last_at = -math.inf
            self._slot = None
            self._connection, self._detail = "connecting", ""
            self._messages = self._matched = self._recent_viewers = 0
            self._last_message = None
            self._video_clock = False
            self._threshold = _MIN_VIEWERS


@dataclass(frozen=True)
class CapturedPart:
    path: Path
    offset: float


@contextmanager
def _source_for_cut(parts: list[CapturedPart], end: float) -> Iterator[Path]:
    if len(parts) == 1:
        yield parts[0].path
        return

    # Recorder names are generated locally. Keep the manifest beside them
    # so FFmpeg can use relative names and seek across the segment seam.
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".ffconcat",
                                     dir=parts[0].path.parent, delete=False) as manifest:
        path = Path(manifest.name)
        manifest.write("ffconcat version 1.0\n")
        ends = [part.offset for part in parts[1:]] + [end]
        for part, next_offset in zip(parts, ends):
            manifest.write(f"file '{part.path.name}'\nduration {next_offset - part.offset:.6f}\n")
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


class ChatClipEditor:
    def __init__(self, reactions: ChatReactions):
        self.reactions = reactions
        self._parts: deque[CapturedPart] = deque(maxlen=4)
        self._last_clip_end = 0.0

    def remember(self, source: Path, offset: float) -> None:
        self._parts.append(CapturedPart(source, offset))

    def render_ready(self, output: Path, creator: str, *, finished: bool,
                     check_active: Callable[[], None], on_clip: Callable[[dict], bool],
                     on_error: Callable[[str], None], **framing) -> None:
        if not self._parts:
            return
        latest = self._parts[-1]
        end = latest.offset + ffprobe_duration(latest.path)
        for burst in self.reactions.take_ready(end, finished=finished):
            start = max(self._parts[0].offset, burst.at - _LEAD_IN, 0.0)
            stop = min(start + _CLIP_LENGTH, end)
            if finished and stop - start < _MIN_LENGTH:
                start = max(self._parts[0].offset, stop - _CLIP_LENGTH)
            if burst.at < self._last_clip_end or not start <= burst.at < stop or stop - start < _MIN_LENGTH:
                continue
            parts = list(self._parts)
            next_offsets = [part.offset for part in parts[1:]] + [end]
            relevant = [(part, next_offset) for part, next_offset in zip(parts, next_offsets)
                        if part.offset < stop and next_offset > start]
            if not relevant:
                continue
            check_active()
            length = round(stop - start, 3)
            destination = output / f"chat_{round(start * 1000):010d}.mp4"
            try:
                with _source_for_cut([part for part, _ in relevant], relevant[-1][1]) as source:
                    render_short(source, destination, start - relevant[0][0].offset, length,
                                 creator, "CHAT REACTION", **framing)
            except (OSError, RuntimeError) as exc:
                on_error(f"Twitch chat clip at {start:.0f}s could not render. {exc}")
                continue
            published = False
            try:
                check_active()
                published = on_clip({
                    "path": str(destination), "start": round(start, 3), "length": length,
                    "score": burst.score, "title": "Twitch chat reaction" if burst.kind == "chat" else "Stream highlight",
                    "reason": _reason(burst),
                })
            finally:
                if not published:
                    destination.unlink(missing_ok=True)
            if published:
                self._last_clip_end = stop
