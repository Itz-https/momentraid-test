# MomentRaid Live — real livestream watcher + Shorts generator (MVP)

Self-hosted web dashboard for **authorized** YouTube/Twitch livestream recording and **real** vertical MP4 clip creation.

## Features actually implemented

**v1.2 editing controls:** Choose full-gameplay blurred framing or full-screen vertical crop with adjustable left-to-right focus; add an optional custom two-line headline. These controls work in both upload modes. Full-screen crop is manual framing, not AI scene tracking. Auto-recorded streams keep the original blur layout by default.


**New in v1.1:** instant Short maker offers **Auto highlights** (audio-based selection) or **Choose exact moment**. The manual mode previews the uploaded video in Safari, with 3–90 second start/end sliders, and cuts the exact chosen range into a vertical MP4. It is not semantic AI.


| Feature | Status |
|---|---|
| Web dashboard + library with MP4 preview/download | ✅ |
| Upload an MP4/MOV/MKV/WebM to generate 9:16 Shorts | ✅ Works without API keys |
| Find energetic moments from audio peaks/contrast | ✅ Heuristic, **not AI understanding** |
| Portrait video with full-width gameplay and blurred side/background + title overlay | ✅ |
| Optional on-device speech-to-text captions (faster-whisper) | ✅ If installed/enabled; extra processing |
| Watch YouTube channel IDs or @handles for LIVE streams | ✅ Needs YouTube Data API key + quota |
| Watch Twitch usernames for LIVE streams | ✅ Needs Twitch developer app keys |
| Start recording detected lives via Streamlink + FFmpeg | ✅ Best-effort, platform support/permissions required |
| Save the complete livestream locally | ✅ Recording segments are ~2 minutes by default; the full stream is merged after the stream ends |
| Automatically make clips during an approved livestream | 🧪 Incremental finalized-chunk worker added in v1.7; simulated tests pass, real platform test pending |
| Optional Telegram ready notifications | ✅ Needs bot token and chat ID |
| X/Twitter live support | ❌ Not included in MVP |
| Auto-post to YouTube Shorts/Instagram Reels | ❌ Deliberately not enabled |
| Semantic AI understanding, face tracking, pro motion graphics | ❌ Roadmap |
| 24/7 operation without your computer/server running | ❌ Requires always-on host |

### Important copyright and platform rules

Only use this app for **your own streams**, a creator you represent, or content for which you have necessary rights and an authorized capture method. YouTube's terms restrict downloading/copying video without permitted authorization, and editing a video doesn't automatically grant redistribution rights. Platform-approved clips/VOD downloads and direct creator-supplied recordings are preferred. Streamlink does not bypass DRM, restrictions, paywalls, or access controls. The permissions checkbox is an acknowledgment, not proof of actual rights.

## 1. Install

You'll need a **computer or Linux server** with **Python 3.11+**, **FFmpeg** and disk space. This is a Python web application, not a GitHub Pages site. You may *open the dashboard on an iPad*, but the recording/processing engine must run elsewhere.

Install FFmpeg:
- macOS: `brew install ffmpeg` (requires Homebrew)
- Windows: `winget install Gyan.FFmpeg` (open a new terminal afterwards)
- Ubuntu/Debian: `sudo apt update && sudo apt install ffmpeg`

Unzip the project, open a terminal in the `momentraid-live` folder and run:

```bash
python -m venv .venv
```

Activate it:
- Mac/Linux: `source .venv/bin/activate`
- Windows PowerShell: `.venv\Scripts\Activate.ps1`

Then:

```bash
pip install -r requirements.txt
cp .env.example .env  # Mac/Linux. On Windows, manually copy this file.
python app.py
```

Open **http://127.0.0.1:8000** on the same device. The web app starts automatically monitoring saved creators while the server is running.

**First try:** Skip all API keys. Upload your own 60–120 second gameplay video under **Instant Short maker**. Once processing finishes, scroll down to **Your clip library**. This tests the core video editing pipeline end to end.

## 2. Enable automatic live detection

Make a copy of `.env.example` named `.env`, edit the values, and restart the app.

### YouTube

1. Create a project in [Google Cloud Console](https://console.cloud.google.com/).
2. Enable **YouTube Data API v3** and create an API key. Restrict and protect your key appropriately.
3. Add `YOUTUBE_API_KEY=...` to `.env`.
4. Add a YouTube channel by `@handle`, `https://www.youtube.com/@handle` or `UC...` channel ID.

The app uses the official `channels.list(forHandle=...)` and `search.list(eventType=live)` methods. As of November 2026, YouTube documents a *default quota of 100 search.list calls per day*, separate from general daily units. The app polls **once per 20 minutes per channel**, so a single channel uses up to ~72 searches per day; **two continuously monitored YouTube channels can exceed the default search quota**. Manual checks also consume calls. Live detection can be up to 20 minutes late and can miss short streams. Actual recording is best-effort and depends on platform availability and rights; no guarantee for every YouTube live.

### Twitch

1. Create a developer application on [Twitch Developer Console](https://dev.twitch.tv/console/apps).
2. Put the app's Client ID and Client Secret in `.env`.
3. Add a Twitch creator username or channel URL in the dashboard.

Twitch uses the official **Get Streams** API with an app access token. It checks about every 2 minutes. Recording uses Streamlink and can fail if stream access is restricted or changes.

### Telegram alerts (optional)

Create a Telegram bot with BotFather, start a chat with the bot, obtain your chat ID, then set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`. Telegram notifications are sent when a stream is detected, when a clip is ready, and when the job completes. If Telegram isn't configured, the dashboard still works and refreshes every 12 seconds.

## 3. Optional local captions

The base app intentionally does **not** install a giant AI model. To add automatically transcribed captions:

```bash
pip install faster-whisper
```

Set `ENABLE_CAPTIONS=true` in `.env`, restart, and try an upload. The first use downloads a Whisper model (`WHISPER_MODEL=tiny` by default). It uses local CPU, may take time, and caption quality can be inaccurate for gameplay or mixed-language speech. Requires FFmpeg with `ass` subtitle filter. Otherwise clips still render, without captions. Auto-captions are not required for the base pipeline.

## 4. How it works, in plain English

- **Watcher** checks authorized creator accounts through YouTube or Twitch APIs.
- **Streamlink** reads a supported livestream; **FFmpeg** writes 10-minute video chunks.
- After the stream ends, FFmpeg merges those chunks into `data/recordings/<job>/full_stream.mkv`.
- The **highlight estimator** listens for louder, more dynamic stretches. This is a basic algorithm and may miss jokes, plot reveals, visual-only events, or exciting moments without loud audio.
- **Editor** makes short 720×1280, H.264 portrait MP4s. It keeps horizontal gameplay visible against a blurred background, overlays a headline, and can optionally transcribe captions.
- Files live in `data/`; **Clip library** serves generated clips for review and download.

Uploads generate clips in a background thread. Livestreams only produce clips **after the recording ends** (not midstream yet). Videos are *not* automatically posted to social platforms.

### Recommended roadmap

1. **V1 (this repo)**: reliable upload→Shorts pipeline, plus permission-based auto-watch and capture.
2. **V2**: process live segments before stream ends, built-in chat spikes/markers and game-event highlights.
3. **V3**: opt-in multimodal AI scoring, speech/visual cues, speaker/face tracking, better framing, animated word-level captions.
4. **V4**: review/editor with timelines and quality presets, multi-channel scale, secure accounts, object storage, approved publish integrations.

## 5. Cost and hosting

- Local development: software is free/open source. You pay for your own electricity, compute, storage and internet.
- Optional **always-on VPS**: usually paid; needs sufficiently powerful CPU, storage and bandwidth. Video editing can be compute-heavy. A free web hosting tier or GitHub Pages **will not keep a continuous recorder running**.
- An iPad is fine for the **browser interface**. It cannot independently host this Python/FFmpeg server using Safari.
- The app has **no account/login system**. It binds to `127.0.0.1` by default. **Never open it to the public internet as-is**; use an authenticated private tunnel or add authentication/HTTPS before remote deployment.
- Respect API quotas, creator/platform licensing, clip review, and upload rights.

## Troubleshooting

- **`ModuleNotFoundError`**: activate `.venv`, then `pip install -r requirements.txt`.
- **`ffmpeg not found`**: install FFmpeg and reopen the terminal.
- **API key missing**: edit `.env` and restart `python app.py`.
- **YouTube 403 quota error**: reduce monitored YouTube creators/polls, and check Google Cloud quotas.
- **Stream detected, recording fails**: inspect `data/recordings/<job>/recorder.log`. Some streams are inaccessible or not supported by Streamlink. Have the creator share their recording instead.
- **No good highlights**: the first version scores audio; pick a higher-energy game recording or improve its scoring in `engine.py`.
- **Status stuck after shutdown**: the app must remain running to record; it marks interrupted jobs after a restart.

## Verify without API keys

Run `pytest -q` (install `pytest` if needed), or upload a short authorized sample video. Tests cover parsing, ranking and an actual FFmpeg MP4 clip render.

MIT licensed. This is a **working MVP**, not a production SaaS or a guaranteed YouTube/Twitch recorder.

## iPad via GitHub Codespaces

For the shortest first test on an iPad, see [IPAD_QUICKSTART.md](IPAD_QUICKSTART.md). The devcontainer installs FFmpeg and Python dependencies. Keep the forwarded web port **private** and test only with content you're authorized to edit.

## Auto Highlight Reel (v1.4)

The **🎬 Auto highlight reel** option is a proper multi-cut montage workflow, not a single 32-second crop.

1. Upload a video from Safari. It is split into 1 MiB HTTP requests to avoid the Codespaces 413 upload problem.
2. FFmpeg reads the audio peaks and samples visual motion/scene changes (one frame per second).
3. MomentRaid ranks short windows and selects up to **5 distinct moments**, putting its strongest candidate first.
4. It cuts each moment, adds your title/labels, makes 9:16 clips using the chosen framing, then joins them into **one MP4**.
5. The clip library shows the finished montage and a **Download selected moments** JSON file with its cut timestamps.

**Accuracy:** This is free, offline *heuristic* video analysis, **not a model that understands a joke, a police chase or the actual story of a game**. Motion, noise and flashy menus can still be falsely scored as highlights. Preview the result and review the cut list before publishing. To recognize semantic events, a future update needs a vision/language model, game-specific detectors, or human correction.

**Performance:** Rendering multiple 720×1280 segments is CPU-intensive; each source segment is time-bounded and title overlays are not endlessly looped to avoid stuck exports. Codespaces still isn't a 24/7 video server.

**Test:**
```bash
python -m pip install pytest httpx
python -m pytest -q tests/test_montage.py
```

Keep the Codespaces port Private. Only upload footage you own or have sufficient rights to edit and publish.

## 🧠 AI Story Editor (v1.5) — complete-event highlights

**Problem solved in the design:** the old audio+motion montage sometimes ended *before* an ace, crash, victory or joke actually finished. AI Story Editor uses **one external AI provider, Google Gemini 3.6 Flash**, to analyze the **video and audio together** and identify complete story arcs. Its timestamp plan identifies:
- `start`: where the important action/buildup begins;
- `climax`: the FINAL decisive action (for example, the fifth kill);
- `payoff_end`: after the result, confirmation and reaction.

The local editor adds ~4 seconds of leading context and ~7 seconds after the payoff, merges overlapping proposals and **does not trim a long completed event to an arbitrary eight-second clip**. It then renders one chronological AI Story Reel with a downloadable `cut_list.json` containing event descriptions and timestamps.

This is **game-agnostic**, not coded to Valorant alone: the same instructions ask the model to complete GTA chases, Minecraft achievements, funny fails, etc. The system still depends on AI judgment, video quality and timestamps; review each Short before publishing. **It is not guaranteed to catch every ace or event.**

### Setup on iPad / GitHub Codespaces

1. Go to [Google AI Studio's API key page](https://aistudio.google.com/api-keys) and create a Gemini Developer API key (subject to your account eligibility and limits). **Never paste the key into ChatGPT or a GitHub commit.**
2. Open your private Codespaces editor. Copy `.env.example` to `.env` if needed. The repo's `.gitignore` excludes `.env`.
3. In `.env`, set `GEMINI_API_KEY=your-key-here`. Do not put quotation marks or spaces after the equals sign.
4. Stop MomentRaid in Terminal with Ctrl+C, then run `git pull`, `python -m pip install -r requirements.txt`, `python app.py` (one command at a time).
5. Refresh port 8000 in Safari; under Instant Short Maker select **🧠 AI Story Editor** and check **I agree to send this video to Google Gemini**. Upload an authorized 1–5 minute gameplay video.
6. Wait for a job to finish. Open **AI STORY REEL** in Clip Library and use **Download selected moments** to inspect the proposed cuts.

The mode is optional; **Auto Highlight Reel (offline)** and manual editing still work without Gemini or Claude Pro.

**Updated v1.6 limits:** Sources of 10 minutes or less go to Gemini directly. Longer sources (up to 8 hours when the file fits the existing 2 GiB upload limit) use local audio/keyframe activity scanning to choose up to three 130-second excerpts. Gemini sees only the stitched, lower-resolution excerpts. This first pass does not guarantee finding all important plays; progressive livestream processing and more complete coverage are still future work. Google offers limited free Gemini API usage depending on project/model quota; if the quota is exceeded, the job reports a failure instead of pretending it used AI. **Free-tier Google API input may be used to improve Google's products.** Obtain creator/footage rights before uploading it to Google, and do not use confidential recordings. Uploaded Gemini File API objects are deleted on a best-effort basis after analysis; Google controls underlying retention. Video AI calls have **not** yet been tested with the user's own API key.

### If Gemini says HTTP 503 / high demand

This is **server overload**, not an invalid video or necessarily a bad key.
The Google SDK already retries transient failures internally. MomentRaid now
attempts a **single video-capable fallback model** (`gemini-3.5-flash-lite`)
after `gemini-3.6-flash` returns persistent 503. The fallback can be less
accurate. The same uploaded Google file reference is reused, and deleted on a
best-effort basis when analysis ends.

**No need to upload the video again:** When Processing Activity shows **FAILED**
for an AI Story Editor job, tap **↻ Retry AI**. This retries the saved file in
Codespaces after asking you to agree to send it to Google again. If both models
are overloaded, wait and retry later; don't repeatedly hammer the API. Keep
your Codespace running until processing completes. Old failed AI jobs are
recognized by their Gemini error message too.

Only `503` / `UNAVAILABLE` triggers the alternate model. Errors such as 400
(invalid request), 401/403 (key or permission), and 429 (quota limits) are not
blindly retried by this application. The fallback still relies on Google's
availability and remaining model quota.


## v1.6 — candidate-first AI processing for longer recordings

This is one focused backend efficiency milestone, **not** real-time stream clipping yet.
For authorized uploads **over 10 minutes**, MomentRaid first performs a local audio-activity scan and low-resolution keyframe-motion scan. It chooses up to three ~130-second excerpts, spread across long timelines, compresses them into one ~480p/8fps preview, and sends only that preview to Gemini after the user selects AI mode and consents. After Gemini finds completed events, their timestamps are mapped back to the original full-resolution source for the final vertical MP4. Events that cross an excerpt boundary are rejected instead of being cut before their payoff. Jobs show **SCANNING → ANALYZING → PROCESSING**.

**Limits:** Up to 8 hours of source time *if the existing 2GB upload cap allows it*. The current shortlist covers only up to ~6.5 minutes of candidate footage. It can therefore **miss many important events**, especially quiet action or a payoff that falls outside an excerpt. 480p preview quality can also make tiny HUD/kill-feed text difficult for AI to read. Processing large source recordings can still take significant CPU time, and Google 503/quotas can still fail. This is not yet an always-on, incremental livestream engine. Next milestone: analyze the stream in overlapping chunks and ensure every time period gets appropriate candidate coverage, with checkpoints and a measured cost budget.

The new pipeline uses only the existing FFmpeg/NumPy tools and does not import the source code of the unrelated GitHub projects shown in the Instagram post. No new billing/service was added.

## v1.7 — incremental livestream clipping (experimental)

**Original MomentRaid goal:** detect and capture an approved live stream and make clips **before the stream ends**. The v1.7 recorder now splits an authorized Streamlink capture into about 2-minute MKV files and starts a separate highlight worker immediately. Closed segments can be processed while the next segment is still recording. The original full recording is still merged after the livestream ends.

The worker uses **two primary segments**, **one earlier closed segment** for buildup and **one later closed segment** for payoff. Gemini highlights are restricted to climaxes occurring in the primary portion so a lookahead-only highlight is not duplicated when the next window arrives. Completed clips appear in the existing Clip Library during the live recording. The first clips generally cannot be produced until **at least ~6 minutes** have elapsed, plus AI and rendering time; actual segment boundaries depend on keyframes. This is *near-live*, not second-by-second.

**Two permissions:** The existing checkbox confirms permission to record and reuse the creator's stream. The new *optional live Gemini editing* checkbox separately confirms permission to send excerpts to Google's servers. By default, the worker uses offline audio/movement estimation and does not call Google. Gemini live analysis only runs when it is explicitly selected **and** `GEMINI_API_KEY` is configured. Keep the Codespaces port Private.

**Cost protection:** `LIVE_AI_MAX_WINDOWS=8` (default) caps Gemini analysis windows **per livestream** to prevent accidental unbounded paid/quota usage; recording continues after reaching the cap but automatic Gemini highlights pause. Set `LIVE_AI_MAX_WINDOWS=0` to disable Gemini live analysis entirely. `LIVE_SEGMENT_SECONDS=120` controls chunk time (30–600s supported). The current opt-in can use Google free-tier quota and may fail during a 503 outage; window errors go to `data/recordings/<job_id>/live_processing.log` rather than stopping the recorder. Real streams and platform-specific recording remain unverified.

**Laptop/Codespaces smoke test (no platform credentials or external video uploads required):**
```bash
git pull
python -m pip install -r requirements.txt
python -m pip install pytest httpx
python -m pytest -q tests/test_live_engine.py
```
A passing result validates finalized-chunk detection, lookbehind/lookahead, remuxing, and timestamp mapping with synthetic gameplay. It does **not** establish that Twitch or YouTube recording works with every channel. A real integration test requires an approved live creator, platform API credentials and a continuously running server.

**Known limits:** The watcher polls; while streams are live, only **finalized** chunks are analyzed. Each stream has one video worker, and very slow AI/rendering can lag behind a long stream. A completed sequence can still be missed at context boundaries; the available lookbehind/lookahead reduces, but does not eliminate, that risk. On Codespaces shutdown, jobs do not resume automatically. Automatic creator monitoring already requires YouTube/Twitch API keys and permissions. This is not 24/7 production hosting.

## v1.7.1 — Emergency stop and accidental-channel recovery

Creator Watchlist now has visible **Pause / Resume** and **Remove** buttons. Pausing or removing a creator **also requests cancellation of any currently recording jobs** belonging to that creator and terminates that job's Streamlink/FFmpeg recorder processes. **Remove** deletes only the watchlist entry, not previously completed clips. Processing Activity displays **Stop recording** for active livestream jobs or **Cancel processing** for active upload jobs. Stopping a stream automatically pauses its creator so it is not started again by the next poll.

Status changes to **STOPPING** while shutdown is in progress and **CANCELLED** when the worker exits. When a Gemini request or FFmpeg render is already underway, cancellation may take longer than the recorder termination; no additional clips from the canceled job are published after the stop is requested. Already completed clips remain in the library. Closing Safari alone does **not** stop server-side recording or processing. Removing an unauthorized channel does not retroactively grant permissions.

Run `python -m pytest -q tests/test_stop_controls.py` after `git pull --ff-only` to verify cancellation API logic. This uses a temporary test database, synthetic fake recorder objects and no real livestreams. Real-world stop timing should still be verified with a stream you are authorized to capture.

## v1.7.2 — See a live Short without recording a public stream

Press **TRY LIVE CLIP DEMO (SAVED VIDEO)** below Creator Watchlist. This one-click demo uses the most recent **completed, user-authorized upload of at least 40 seconds** already saved in `data/uploads`. It never accesses YouTube, Twitch, chat, or Gemini.

The demo creates approximately 8-second low-resolution replay chunks, exposes them progressively to the **same live window observer and offline montage renderer** used by the actual recorder, and waits for a Short to be registered before finishing its simulated stream. You can watch the job show **RECORDING** in Processing Activity and then find the real rendered MP4 in **Clip Library**. It changes no creator monitoring settings, does not delete the original uploaded video, and uses no external stream footage.

This is a *replay simulation*, not proof of successfully recording a real platform stream. It tests the incremental chunk-to-clip chain end-to-end. If you have no suitable upload, the button tells you to upload an authorized gameplay MP4 of at least 40 seconds first.

Run `python -m pytest -q tests/test_demo_live.py` to test the demo startup and library integration. These tests use a fake clip renderer for speed; the existing live-engine tests cover FFmpeg remuxing and the real button uses the offline renderer.

