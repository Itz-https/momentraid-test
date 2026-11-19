"""Optional game-agnostic Gemini video-understanding editor for MomentRaid.

This module plans complete story moments (setup -> decisive event -> confirmation)
and then uses the existing local FFmpeg renderer to make a reel. Gemini is the
only external AI provider; no API request happens without explicit user opt-in.
"""
from __future__ import annotations

import json
import math
import random
import subprocess
import tempfile
import time
from pathlib import Path

from engine import ProcessingError, ffprobe_duration, render_short

MODEL = "gemini-3.6-flash"
FALLBACK_MODEL = "gemini-3.5-flash-lite"  # accepts video; lower-cost/quality fallback
MAX_AI_DURATION = 30 * 60  # cap one API call, budget and reliability; long streams later
MAX_AI_SIZE = 2 * 1024 * 1024 * 1024

PROMPT = """You are a careful, professional SHORT-FORM VIDEO HIGHLIGHT EDITOR.
Watch and listen to the entire provided video, regardless of which game is shown
(Valorant, GTA, Minecraft, Roblox, sports, any game or real-life video).

Your responsibility is not to find random noise; find COMPLETE, COHERENT,
INTERESTING EVENT ARCS. An event arc means setup/build-up -> important climax
-> visible/audible completion or result -> an appropriate reaction/aftermath.

MOST IMPORTANT RULE: NEVER recommend a cut that ENDS JUST BEFORE THE CLIMAX.
For a shooter multi-kill / ace, the start must include the setup or FIRST
important kill, the climax timestamp must be the FINAL decisive kill, and
payoff_end must be AFTER the confirmation (e.g. 'ACE' message, victory result,
or the player's reaction). If a five-kill sequence lasts 45 seconds, KEEP THE
ENTIRE SEQUENCE rather than breaking it into five 8-second clips. The same
principle applies to GTA chases, crashes, funny fails, story reveals,
completion of a challenge, jump scares, wins, and plot payoffs.

Use the footage to locate events; do not invent what you cannot see/hear.
If an event never concludes in the video, do not pretend it does. Prefer ONE
complete good highlight over several incomplete random clips. Return up to
FOUR distinct, non-duplicate events, ideally 12–65 seconds, but a
complete major event can last up to 170 seconds if necessary; never drop the
final payoff just to shorten the clip. Include only events interesting enough to show. Return fewer if needed. Times MUST be numeric
SECONDS from the START of this video, between 0 and its duration; do not
return MM:SS strings. Output JSON only, of this exact shape:
{"moments":[{"start":15.0,"climax":34.0,"payoff_end":39.0,
"score":0.9,"reason":"A specific short description of the fully finished event"}]}

Definitions: start = beginning of buildup/setup; climax = the decisive final
moment (e.g. FINAL kill, not an earlier kill); payoff_end = the timestamp at
which the event and its immediate visible/audible reaction have FINISHED.
All event timestamps must satisfy start < climax < payoff_end.
If nothing meaningful is shown, return {"moments":[]}.
"""


def _number(value):
    if isinstance(value, bool):
        raise ValueError("Boolean is not a timestamp")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("Timestamp is non-finite")
    return value


def choose_complete_events(data: dict, duration: float, max_events: int = 4) -> list[dict]:
    """Validate AI timestamp proposals; pad AFTER the verified payoff, never before it."""
    if not isinstance(data, dict) or not isinstance(data.get("moments"), list):
        raise ProcessingError("AI returned no usable event timeline")
    if not math.isfinite(duration) or duration < 3:
        raise ProcessingError("Invalid source duration")
    events = []
    for raw in data["moments"][:20]:
        if not isinstance(raw, dict):
            continue
        try:
            beginning = _number(raw["start"])
            climax = _number(raw["climax"])
            payoff = _number(raw["payoff_end"])
            score = min(1.0, max(0.0, _number(raw.get("score", 0.5))))
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        # Invalid arcs and timestamps beyond the video are discarded, not guessed.
        if not (0 <= beginning < climax < payoff <= duration + 0.15):
            continue
        # Require actual time after the climax so the moment demonstrably concludes.
        if payoff - climax < 0.8:
            continue
        start = max(0.0, beginning - 4.0)
        end = min(duration, payoff + 7.0)
        # Never chop a full event merely to satisfy an arbitrary clip duration.
        if end - start < 5.0 or end - start > 175.0:
            continue
        reason = str(raw.get("reason", "Completed highlight"))[:220]
        events.append({"start": round(start, 2), "duration": round(end - start, 2),
                       "score": round(score, 3), "climax": round(climax, 2),
                       "payoff_end": round(min(payoff, duration), 2), "reason": reason})
    if not events:
        raise ProcessingError("AI couldn't identify a completed highlight. Try a longer, clearer video, or use manual mode.")
    # Merge overlapping proposals, because they may be stages of ONE ace/chase.
    events.sort(key=lambda c: c["start"])
    merged = []
    for event in events:
        if merged:
            old = merged[-1]
            old_end = old["start"] + old["duration"]
            event_end = event["start"] + event["duration"]
            union_end = max(old_end, event_end)
            if event["start"] <= old_end + 2.0 and union_end - old["start"] <= 175:
                old["duration"] = round(union_end - old["start"], 2)
                old["score"] = max(old["score"], event["score"])
                old["climax"] = max(old["climax"], event["climax"])
                old["payoff_end"] = max(old["payoff_end"], event["payoff_end"])
                old["reason"] += " / " + event["reason"][:100]
                continue
        merged.append(event)
    # Choose the strongest completed arcs, but keep the reel chronological.
    # Prioritize complete events, never truncate at an arbitrary total-reel limit.
    chosen = []
    total = 0.0
    for event in sorted(merged, key=lambda v: -v["score"]):
        if total + event["duration"] <= 179.0:
            chosen.append(event)
            total += event["duration"]
        if len(chosen) == max_events:
            break
    if not chosen:
        raise ProcessingError("No complete highlight fits in a 3-minute Short")
    return sorted(chosen, key=lambda v: v["start"])


def _is_overloaded(exc: Exception) -> bool:
    """Retry only temporary 503/504 failures, not bad credentials or quota errors.

    Gemini may return 504 DEADLINE_EXCEEDED when video inference times out.
    """
    code = getattr(exc, "code", None)
    status = str(getattr(exc, "status", "")).upper()
    details = str(exc).upper()
    if str(code) in ("503", "504"):
        return True
    if status in ("UNAVAILABLE", "DEADLINE_EXCEEDED"):
        return True
    return (("503" in details and "UNAVAILABLE" in details)
            or ("504" in details and "DEADLINE_EXCEEDED" in details))


def analyze_with_gemini(source: Path, duration: float, key: str, *, client=None,
                        poll_seconds: float = 3.0, retry_sleep=time.sleep) -> list[dict]:
    """Upload to Gemini once, ask for coherent events, immediately delete file reference.

    client is injectable for offline tests. The key stays server-side.
    """
    if not key:
        raise ProcessingError("AI Story Editor needs GEMINI_API_KEY in your private Codespaces .env file")
    if duration > MAX_AI_DURATION:
        raise ProcessingError("AI Story Editor currently accepts up to 30 minutes per video. Trim a section first; long-stream analysis is planned.")
    if source.stat().st_size > MAX_AI_SIZE:
        raise ProcessingError("Gemini free-tier upload exceeds 2 GB")
    if client is None:
        try:
            from google import genai
            from google.genai import types
        except ImportError as exc:
            raise ProcessingError("Install Google AI SDK: python -m pip install -r requirements.txt") from exc
        # Avoid unbounded automatic retries.
        # Let video analysis take a little longer; MomentRaid handles a bounded
        # fallback on temporary 503 or 504 errors without reuploading the file.
        client = genai.Client(
            api_key=key,
            http_options=types.HttpOptions(
                timeout=150_000,  # milliseconds; video inference can exceed 90 seconds
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
    remote = None
    try:
        remote = client.files.upload(file=str(source))
        deadline = time.monotonic() + 150
        while True:
            state = getattr(getattr(remote, "state", None), "name", None)
            if state == "ACTIVE":
                break
            if state == "FAILED":
                raise ProcessingError("Google could not process this video. Try MP4 with H.264/AAC.")
            if time.monotonic() >= deadline:
                raise ProcessingError("Google video upload processing timed out")
            time.sleep(poll_seconds)
            remote = client.files.get(name=remote.name)
        # Bounded SDK calls: try one alternate video model for 503/504.
        # Reuse the same uploaded file; never repeat the upload or retry bad keys.
        response = None
        model_used = MODEL
        for model_index, model_name in enumerate((MODEL, FALLBACK_MODEL)):
            try:
                response = client.models.generate_content(
                    model=model_name, contents=[remote, PROMPT],
                    config={"response_mime_type": "application/json"},
                )
                model_used = model_name
                break
            except Exception as exc:
                if not _is_overloaded(exc):
                    raise
                if model_index == 0:
                    retry_sleep(random.uniform(1.5, 3.5))
                    continue
                raise ProcessingError(
                    "Google Gemini could not complete video analysis with either model "
                    "(temporary 503/504 outage or timeout). "
                    "Your original video is still saved; tap Retry AI later."
                ) from exc
        raw = (response.text or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
        try:
            events = choose_complete_events(json.loads(raw), duration)
            for event in events:
                event["ai_model"] = model_used
            return events
        except (json.JSONDecodeError, TypeError) as exc:
            raise ProcessingError("Gemini returned an unreadable timeline; try again") from exc
    except ProcessingError:
        raise
    except Exception as exc:
        # Keep remote error readable without leaking the API key.
        detail = str(exc).replace(key, "[hidden API key]")[:350]
        raise ProcessingError("Gemini could not analyze the video: " + detail) from exc
    finally:
        if remote is not None:
            try:
                client.files.delete(name=remote.name)
            except Exception:
                pass


def make_ai_story_reel(source: Path, output_dir: Path, creator: str, api_key: str,
                       *, headline: str = "BEST GAMING MOMENTS", layout: str = "auto",
                       focus: float = 50, subtitles: bool = False, on_clip=None,
                       on_progress=None, analyzer=analyze_with_gemini) -> list[dict]:
    """Plan completed arcs using video AI, then locally render one coherent montage."""
    duration = ffprobe_duration(source)
    if duration > 600:
        # Long uploads: shortlist local audio/visual activity, upload only a
        # compact excerpt reel to Gemini, then map completed events back to the
        # ORIGINAL recording. Short uploads keep the proven direct path.
        from smart_pipeline import analyze_long_video
        picks = analyze_long_video(source, duration, api_key,
                                   analyzer=analyzer, on_progress=on_progress)
    else:
        picks = analyzer(source, duration, api_key)
    # Expose when AI analysis finished and FFmpeg rendering begins.
    if on_progress is not None:
        on_progress("processing")
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / "ai_story_reel.mp4"
    with tempfile.TemporaryDirectory(prefix="momentraid-ai-") as scratch:
        temp = Path(scratch)
        cuts = []
        for i, event in enumerate(picks):
            video = temp / f"story_{i:02d}.mp4"
            title = headline if i == 0 else f"STORY {i+1} / {len(picks)}"
            render_short(source, video, event["start"], event["duration"],
                         creator, title, subtitles=subtitles, layout=layout, focus=focus)
            cuts.append(video)
        listing = temp / "concat.txt"
        listing.write_text("".join(f"file '{path.name}'\n" for path in cuts))
        run = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                              "-f", "concat", "-safe", "0", "-i", str(listing),
                              "-c", "copy", "-movflags", "+faststart", str(output)],
                             capture_output=True, text=True, timeout=180, cwd=temp)
        if run.returncode or not output.exists() or output.stat().st_size < 1000:
            output.unlink(missing_ok=True)
            raise ProcessingError("Could not join AI story clips: " + run.stderr[-500:])
    timeline = {"type": "ai_story_reel", "method": f"Gemini {picks[0].get('ai_model', MODEL)} video understanding",
                "source_duration": round(duration, 2), "segments": picks,
                "output_duration": round(sum(p["duration"] for p in picks), 2),
                "review_required": True}
    (output_dir / "cut_list.json").write_text(json.dumps(timeline, indent=2), encoding="utf-8")
    clip = {"name": output.name, "path": str(output), "start": picks[0]["start"],
            "length": round(sum(p["duration"] for p in picks), 2),
            "score": round(max(p["score"] for p in picks), 3)}
    if on_clip:
        on_clip(clip)
    return [clip]