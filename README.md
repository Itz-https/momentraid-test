# MomentRaid Live

Watch Twitch and YouTube creators you have permission to record. MomentRaid starts capturing when it detects a supported broadcast and saves vertical highlights while the stream is running. Preview and download the clips in **Library** to post yourself.

## Install

Use Python 3.11 or newer and FFmpeg with `ffprobe` and `libx264`. Install FFmpeg with `brew install ffmpeg` on macOS, `winget install Gyan.FFmpeg` on Windows, or `sudo apt install ffmpeg` on Debian or Ubuntu.

In the project folder, run `python -m venv .venv`. Activate it with `source .venv/bin/activate` on macOS or Linux or `.venv\Scripts\Activate.ps1` in Windows PowerShell.

```sh
python -m pip install -r requirements.txt
python app.py
```

Open the dashboard on the host. For Safari on an iPad, follow the private Codespaces setup. [Local dashboard](http://127.0.0.1:8000) · [iPad quick start](IPAD_QUICKSTART.md)

## Monitor a creator

Copy `.env.example` to `.env`. Set credentials for the platform and restart MomentRaid. Keep your `.env` private.

- **Twitch** — Register a developer app and set `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET`. Enter a username or channel URL. MomentRaid checks about every two minutes. [Twitch Developer Console](https://dev.twitch.tv/console/apps)
- **YouTube** — Enable YouTube Data API v3 and set `YOUTUBE_API_KEY`. Enter an `@handle`, channel ID, channel URL, or a supported YouTube video or live URL. A video link resolves to its creator. Checks run about every 20 minutes per channel, and manual checks count toward your project’s search quota. [Google Cloud Console](https://console.cloud.google.com/) · [YouTube API quota](https://developers.google.com/youtube/v3/determine_quota_cost)

Open **Watchlist → Add creator**, choose the platform, confirm recording and reuse permission, and select **Start monitoring**. Use **Check now** to check a creator who is already streaming. **Recording** appears after capture receives video. Leave the server running. With the default 120-second segments, the first clip can start processing about two minutes after capture begins. Keyframe spacing and encoding can add time.

MomentRaid uses Streamlink and FFmpeg for capture. YouTube may return `LOGIN_REQUIRED` in Codespaces even when live detection succeeds. If that happens, try your own Twitch stream or import a recording supplied by the creator.

## Make and manage clips

- **Create** imports MP4, MOV, MKV, and WebM recordings up to 2 GiB. Under **Clip settings**, **Auto highlight reel** uses audio activity and visual changes, **Separate highlights** uses audio activity, and **Choose exact moment** lets you set the start and end. Review automatic picks before posting.
- **Library → Clips** previews and downloads 720 × 1280 H.264 MP4s. Each clip shows when it was saved in your browser’s time zone and where it starts in the source recording. Use **Cut list** for individual moments in a reel. **Delete clip** permanently removes the chosen export. **Source videos → Delete source video** removes a finished job’s saved source and keeps its exported clips.
- **Activity** shows jobs and lets you stop a capture or cancel an import. Stopping a capture also pauses the creator. **Pause** and **Remove** in the watchlist stop active captures and keep saved clips.
- **Watchlist → Live replay demo → Start demo** uses a completed import of at least 40 seconds to show how clips appear during capture. It works without platform keys.

## Set the facecam crop

1. In **Watchlist → Add creator**, select **Twitch**, enter the handle or link, and wait for a public snapshot if the creator is live. Choose **Set facecam** to open the larger drawing area and **Vertical clip preview**. Use **Refresh live preview** for a newer image. For YouTube, select **Refresh live preview** to load the public thumbnail, which may show the stream’s cover. If the creator is offline or the image is unsuitable, select **Facecam above gameplay** and choose a **Local reference image or video**, such as a screenshot with the same stream framing.
2. Drag to draw a rectangle around the facecam, or use **Start with rectangle**. Drag inside the rectangle to move it, or drag its lower-right handle to adjust the width and height. **Clear selection** lets you start over. The top panel shows the crop and the lower panel fits the full original video frame.
3. Select **Start monitoring** to add the creator with that crop. For an existing creator, open **Clip settings** and choose **Facecam above gameplay**. Use **Captured frame** and **Load frame** to draw on a saved capture, or **Refresh live preview** to use a public snapshot. Then select **Save settings**. The crop applies to future clips, including upcoming segments of a running capture.

For imports, choose **Facecam above gameplay** in **Create → Clip settings**. Use **Preview time** to sample the original recording, draw the crop, and select **Generate clips**. For footage without a facecam, choose the full-video layout.

## Optional Gemini review

Create a Gemini API key, set `GEMINI_API_KEY` in your private `.env`, and restart MomentRaid. `QUALITY_MODEL` defaults to `gemini-3.8-flash`. In **Activity → Gemini review → Connection and model**, **Test connection** uses your key to look up the configured model. The check sends zero footage. [Get a Gemini API key](https://aistudio.google.com/api-keys)

Enable **Use Gemini to help rank highlights** in the import or creator’s clip settings only with permission to share the footage with Google. API charges and quotas can apply. **Configured** means the server has a key. Job-specific messages such as **Reviewing footage**, **Highlights selected**, **No highlight selected**, **Review failed**, and **Review paused** show the review’s progress and outcome. Try a short, authorized recording to verify video review with your key.

Gemini receives only a compressed audio/video preview. It covers the whole source or live segment up to 150 seconds, or sends three spaced 50-second excerpts from longer footage. The reviewer looks for a lead-in, action, and clear payoff. It may accept zero clips. MomentRaid renders accepted cuts from the original video on your host.

`QUALITY_MAX_WINDOWS` defaults to 20 live review attempts per broadcast. When the cap is reached, capture continues and Gemini review pauses. API errors are shown in the job, and affected segments do not switch to local selection. Local editing is available without a key by leaving the Gemini option unchecked.

## Storage and troubleshooting

Exports are in `data/clips/`. The saved live video and logs are under `data/recordings/<job_id>/`. Capture starts after detection, so the saved video can begin partway through a broadcast. To diagnose capture failures, check `recorder.log` in the job directory. Adjust the segment target with `LIVE_SEGMENT_SECONDS` (30–600 seconds) and the storage location with `MOMENTRAID_DATA_DIR`. Optional Telegram alerts require both `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

Keep Codespaces port 8000 **Private**. Codespaces can suspend and incur charges. MomentRaid has no login system, so use an authenticated private connection for remote access.

```sh
python -m pip install -r requirements.txt pytest httpx
python -m pytest -q
```

MIT licensed.

## Watchlist-first control room (proposed update)

MomentRaid opens to **Watchlist / Live Control Room**. The **Create Clips** screen and **Live Replay Demo** control are removed from the visible dashboard; existing uploads, clips, source recordings, and the compatibility upload/demo APIs are retained to avoid damaging earlier data or breaking integrations. The **Clip Library** and **Activity** views remain available.

Each monitored creator shows its latest capture state, recent clip count, last-check timestamp, latest processing step, and expandable step history. Below the watchlist is a combined timeline, automatically refreshed every 12 seconds. Every event records its own UTC timestamp and is displayed in the browser's local time zone, including seconds. Events cover channel checks, live detection, connection, video receipt, finalized segments, Gemini review/selection/skips, clip publication, fallback processing, errors, and stop/pause.

The activity history is stored in `activity_events` in the existing SQLite database (up to 5,000 recent events). No previous media or jobs are deleted. This log is **best-effort** and never allowed to block a stream; if the database is temporarily unavailable, a particular event may be missing. Old recordings cannot retroactively acquire step-by-step history. For exact stream failures, also inspect the relevant `data/recordings/<job-id>/recorder.log` and `live_processing.log`.

**Why might there be zero clips?** A live stream must first produce a finalized recording segment (default about 120 seconds, and actual keyframes can delay this); if Gemini is enabled it may decline clips with no complete event, time out, exhaust review quota, or pause, and in that case the app intentionally does not switch to a local heuristic for those segments. Offline editing may fail when the source is malformed, too short, or FFmpeg encounters an error. The timeline displays steps; it does not solve provider-access restrictions or guarantee interesting highlights. YouTube Streamlink can still be blocked by `LOGIN_REQUIRED` in Codespaces.

