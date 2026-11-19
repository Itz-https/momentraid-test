# MomentRaid — iPad first test (GitHub Codespaces)

Goal: turn a short video that **you own or have permission to edit** into a vertical clip. **Do not add creator accounts or API keys yet.**

## First step — create a PRIVATE GitHub repository

1. In iPad Safari, open https://github.com/new
2. Under *Repository name*, enter `momentraid-test`.
3. Select **Private**.
4. Select **Add a README file** to initialize the repository.
5. Tap **Create repository**.
6. Return to ChatGPT and say **Done**. ChatGPT can then use the connected GitHub integration to add the project files, subject to repository permissions.

## After the project files appear in the repo

1. Open the repository in Safari, tap **Code** → **Codespaces** → **Create codespace on main**.
2. The included `.devcontainer/devcontainer.json` installs Python packages and FFmpeg in your Codespace. Do not proceed until setup completes.
3. Open **Terminal** in Codespaces and enter:

   ```bash
   python app.py
   ```

4. Open the **Ports** tab and open port `8000` in Safari. Ensure its visibility is **Private**, not Public.
5. In MomentRaid's dashboard, select **Instant Short maker**, choose **Choose exact moment**, and upload a short gameplay video you own. Drag the start/end sliders, or use **Auto highlights** for automatic audio-based selection. Check the rights checkbox and tap process. The clip should appear in **Your clip library**.
6. When finished, stop the server with `Ctrl+C` (using the Codespaces terminal) and stop the Codespace in GitHub to avoid unnecessary billing/usage.

## Important caveats

- This is an upload-to-Shorts test, not a reliable unattended 24/7 recorder.
- Codespaces is temporary development infrastructure, **not** an always-on recording server.
- Keep port `8000` **Private**. This app has no account system. If someone else can reach the port, they may be able to upload or access clips.
- Do **not** commit `.env` files, access tokens, copyrighted video or recordings to GitHub.
- Automatic YouTube/Twitch stream detection has not been verified against actual creator streams yet.
- YouTube and other platform rules may restrict automated stream downloading even if the creator consents. Prefer recordings supplied directly by participating creators.
- Codespaces usage and storage can incur charges beyond your allowance. Review https://github.com/settings/billing before using it for long sessions.

## v1.2 editing quality test

After running `git pull` and `python app.py`, upload your own video and choose **Fill screen · crop the sides**, set **Focus area** to Left/Center/Right, and add a custom headline. Compare the new clip with the default blurred-background version. These features do not require Claude, Whisper, or API keys. Using a high-resolution source video matters far more than choosing a larger output resolution.

## v1.4 — Automatic multi-cut highlight reel

1. Stop the running server with Ctrl+C in Terminal.
2. Run `git pull`, then `python app.py`.
3. Open **Ports → 8000 → Open in Browser**, keeping the port **Private**.
4. Under **Instant Short maker**, choose **🎬 Auto highlight reel**, then **Smart auto crop** or the blurred-background option.
5. Upload an authorized gameplay video. Safari uploads it in small pieces to avoid HTTP 413. Keep the tab open until the upload reaches 100%.
6. Processing Activity will change to **DONE** or **FAILED**. For a longer video, rendering several cuts can take some time on a free Codespace.
7. In **Clip library**, play the **AUTO HIGHLIGHT REEL** and download its MP4. You can also download **SELECTED MOMENTS** to see the timestamps used.

The current editor uses sound and movement to pick candidate highlights. It does *not* understand the story of the game or guarantee all truly important events are included. Review the result before posting.

## v1.5 — AI Story Editor: keeps full ace/chase sequences

1. Get a **Gemini Developer API key** from https://aistudio.google.com/api-keys . The free tier has usage limits and Google may use free-tier input to improve its products.
2. In Codespaces, create or open the **private local file** `.env` (copy from `.env.example` if it does not exist). Add `GEMINI_API_KEY=YOUR_KEY_HERE`. **Never paste this key into ChatGPT or commit `.env`**; `.env` is gitignored.
3. Stop your running server with Ctrl+C. Run `git pull`, then `python -m pip install -r requirements.txt`, then `python app.py` separately.
4. Refresh the Private port 8000 dashboard in Safari. Choose **🧠 AI Story Editor** under Instant Short Maker.
5. Upload a video **you have rights to send to Google and reuse** (try a clear 1–5 minute MP4 first). Check the additional Google AI-upload consent checkbox.
6. After the job is **DONE**, play the **AI STORY REEL** in Clip Library and download **SELECTED MOMENTS** to inspect the AI's timestamps. If the AI cannot find a complete event, you will see a **FAILED** job rather than a fake automatic highlight.

AI Story Editor uses the original video directly for recordings up to 10 minutes. Longer recordings use candidate-first scanning and a compact AI preview (up to 8-hour files, still subject to 2GB upload). It does not yet analyze every minute of a livestream or guarantee every important moment is selected. It may miss events or make wrong timestamp judgments, especially on blurry source footage. It does not require Claude Pro. AI analysis sends footage to Google; offline modes do not.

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

## v1.7 — laptop first test for live chunk processing

Today, stay focused on the original MomentRaid goal. We can test the *livestream recorder's incremental chunk logic* before connecting YouTube/Twitch.

1. In Codespaces, stop `python app.py` with Ctrl+C and run `git pull`.
2. Run `python -m pip install -r requirements.txt` (only if packages are missing), then `python -m pip install pytest httpx`.
3. Run `python -m pytest -q tests/test_live_engine.py`.
4. Expect six offline tests to pass, including detecting closed chunks while the simulated stream is still going and preserving context on both sides of a clip. If it fails, share only the error (not any API keys).
5. Later, for a *real approved livestream*, you'll need Twitch developer Client ID + Secret or a YouTube Data API key in your private `.env`. Add the creator in MomentRaid's Watchlist. The **optional** live Gemini checkbox sends stream excerpts to Google only if you have permission and explicitly opt in. Do not use it on random streamers.
6. Livestream recording needs Codespaces to stay running with port 8000 Private; it won't work when the Codespace is stopped.

The first near-live Short takes **roughly six minutes or more**, plus editing/AI latency, because MomentRaid waits for a completed future segment. The per-stream Gemini budget defaults to eight windows, configured by `LIVE_AI_MAX_WINDOWS`; this may not cover an entire multi-hour stream. A real source/platform test and stress test remain before this is reliable.

## v1.7.1 — Stop / change a creator safely

From the dashboard's **Creator Watchlist**, **Pause** stops future checks and signals any active recorder to stop. **Remove** deletes the creator and also signals active recordings to stop; it does not delete finished clips. In **Processing Activity**, choose **Stop recording** for an active livestream or **Cancel processing** for an upload, then confirm. Live Stop also pauses creator monitoring. A job moves to **STOPPING** until the worker finishes; long external AI calls and video renders may not stop instantly. Closing Safari is **not** a stop action.

Before testing with a real livestream, run `git pull --ff-only` and `python -m pytest -q tests/test_stop_controls.py`. Do not add a random creator and confirm recording rights unless you actually have permission.

## v1.7.2 — One-click live demo

On the dashboard, under **Creator Watchlist**, tap **TRY LIVE CLIP DEMO (SAVED VIDEO)**. This simulates a live stream using your own previously uploaded video (minimum 40 seconds), not another creator's YouTube or Twitch stream. The job appears as **RECORDING** and eventually **DONE**; the output appears in **Clip Library**. The real live-chunk editor is used, offline, with no Gemini API request. Leave MomentRaid running while the demo renders. You can use **Stop recording** to request cancellation. The test can take time on a small Codespace.

Before trying the button, run `git pull --ff-only` and restart `python app.py`; then refresh the website. This is a simulated output demo, not verification of capturing a live platform stream.

