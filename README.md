# MomentRaid Live

MomentRaid watches Twitch and YouTube channels you have permission to record. When a supported stream goes live, it starts capturing and saves vertical MP4 highlights as segments finish. Review and download the clips from **Your clip library** to post them yourself.

Highlight selection, framing, and rendering run locally on the machine hosting MomentRaid. The watcher still needs internet access and platform API credentials to detect and capture a livestream. The **Instant Short maker** and saved-video live demo work without platform keys.

## Install and try a clip

Use a computer or server with Python 3.11 or newer, enough disk space, and FFmpeg with `ffprobe` and the `libx264` encoder.

- **macOS** with Homebrew — `brew install ffmpeg`
- **Windows** — `winget install Gyan.FFmpeg`, then reopen your terminal.
- **Ubuntu or Debian** — `sudo apt update && sudo apt install ffmpeg`

Open a terminal in the repository folder and run `python -m venv .venv` (`py -3 -m venv .venv` also works on Windows). Activate the environment with `source .venv/bin/activate` on macOS or Linux, or `.venv\Scripts\Activate.ps1` in Windows PowerShell.

```sh
python -m pip install -r requirements.txt
python app.py
```

Open [MomentRaid Live](http://127.0.0.1:8000) on the host computer. In **Instant Short maker**, upload 60–120 seconds of footage you own or have permission to edit. Select **Auto highlight reel**, confirm your rights, and generate the clip. It appears in **Your clip library** when the export finishes.

An iPad can run the dashboard in Safari while a computer or private Codespace runs the processing. [iPad quick start](IPAD_QUICKSTART.md)

## Automatic clipping on Twitch

Twitch is the quickest platform to try for live monitoring. MomentRaid checks a watched Twitch channel about every two minutes.

1. Register a Twitch developer application and generate a client secret. [Twitch Developer Console](https://dev.twitch.tv/console/apps)
2. Copy `.env.example` to `.env`. Set `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET` locally, then restart `python app.py`.
3. In **Add a creator**, select **Twitch** and enter a username or channel URL such as `https://www.twitch.tv/example_creator`. Confirm that you have permission to record and reuse their streams and that the capture is permitted by the platform. Select **Start monitoring creator**.
4. Leave the server running. Use **Check live status now** if the creator is already streaming. When capture starts, you can follow it in **Processing activity** and download clips as they appear.

The watchlist shows **Live detected** when the service reports a broadcast, **Connecting** while capture starts, and **Recording** once the first segment starts receiving video. A failed capture is labeled **Capture failed**.

Twitch's Get Streams API supplies the live status. Capture uses Streamlink and FFmpeg and depends on whether the broadcast is available to the host. [Twitch Get Streams](https://dev.twitch.tv/docs/api/reference/#get-streams)

## Monitoring on YouTube

1. Create a Google Cloud project, enable **YouTube Data API v3**, and create a restricted API key. [Google Cloud Console](https://console.cloud.google.com/)
2. Add `YOUTUBE_API_KEY` to your private `.env` and restart the app.
3. Select **YouTube** under **Add a creator**. Enter an `@handle`, channel URL, or `UC…` channel ID. You can also paste a supported YouTube video or live URL. MomentRaid resolves it to the channel and watches that channel for broadcasts.

MomentRaid checks each YouTube channel about every 20 minutes, so a short stream can be missed before it is detected. One continuously monitored channel can use about 72 searches a day. Manual checks also count. Check your project's search quota before adding more YouTube channels. [YouTube API quota](https://developers.google.com/youtube/v3/determine_quota_cost)

YouTube can report that a creator is live while Streamlink reports `LOGIN_REQUIRED` when capture is attempted from Codespaces. The discovery key gives the app permission to query the API. Stream access is controlled separately by YouTube. For this case, try your own Twitch stream for live clipping or upload a recording supplied by the YouTube creator.

## Offline editing

**Instant Short maker** accepts MP4, MOV, MKV, and WebM files up to 2 GiB.

| Mode | Output |
| --- | --- |
| **Auto highlight reel** | One montage of up to five moments selected using audio activity and visual changes, plus a downloadable JSON file with the timestamps. |
| **Classic auto clips** | Separate clips selected using audio activity. |
| **Choose exact moment** | A clip from the 3–90 second range you select in the preview. |

Exports are 720 × 1280 H.264 MP4s. For gameplay with important UI across the frame, use the full gameplay layout with a blurred background. For a filled vertical frame, use the adjustable crop or let the automatic crop estimate the active area once per clip. A custom headline is optional. Review automatic picks before posting. A quiet payoff can be missed, and fast camera movement or menus can rank highly. Previously exported clips remain available in the library after an update.

## Live timing, files, and controls

- **When clips appear** — FFmpeg writes roughly two-minute segments. The offline editor can start as soon as the first segment closes, so allow about two minutes from the start of **capture**, plus processing time. FFmpeg splits on keyframes, which can change the timing. Set `LIVE_SEGMENT_SECONDS` in `.env` to adjust the target between 30 and 600 seconds.
- **Saved files** — Exports go under `data/clips/`. Once the stream ends, the captured footage is joined into `data/recordings/<job_id>/full_stream.mkv`. Capture starts after detection succeeds, so the saved recording may begin partway through the broadcast. Logs are alongside the recording. `MOMENTRAID_DATA_DIR` can point to a different storage location.
- **Retries** — A capture that fails or is interrupted before saving a clip can be retried once on a later check if that broadcast is still live.
- **Stop a job** — In **Processing activity**, select **Stop recording** or **Cancel processing**. Stopping a recording also pauses creator monitoring. A render already in progress can take time to finish stopping. Previously saved clips remain available.
- **Change the watchlist** — **Pause** stops checks and requests a stop for current recordings. **Resume** resumes polling. **Remove** deletes the watchlist entry and stops its recordings while keeping saved clips.
- **Optional alerts** — Set both `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env` to get messages when a stream is detected, a clip is ready, or a job completes.

For a test without a live channel, first finish an authorized upload of at least 40 seconds and select **Try live clip demo (saved video)**. It replays short chunks into the same local editor so you can see an MP4 appear while the simulated recording is still running.

## Hosting and troubleshooting

MomentRaid needs a running host with sufficient storage, CPU, and bandwidth. Keep the server running while recording. Closing the dashboard tab leaves server-side work running. Codespaces can suspend and usage can incur charges. Keep the forwarded port **Private** in Codespaces. The app binds to `127.0.0.1` by default on a regular computer. Use an authenticated private connection for remote access and keep `.env` out of Git.

- **Missing Python packages** — Activate your virtual environment and run `python -m pip install -r requirements.txt`.
- **FFmpeg cannot be found** — Install FFmpeg and run `ffmpeg -version` and `ffprobe -version` to check both commands are on your PATH.
- **Creator is live but there is no video** — Check **Processing activity** and `data/recordings/<job_id>/recorder.log`. For clip editing issues during capture, inspect `live_processing.log` in the same folder if present.
- **YouTube watchlist quota error** — Check the project's quota, reduce the number of watched channels, or wait for quota to reset.
- **Testing the app without platform keys** — The test suite uses synthetic footage and simulated provider responses. Install the test packages and run it with FFmpeg available.

```sh
python -m pip install -r requirements.txt pytest httpx
python -m pytest -q
```

Use MomentRaid for your own broadcasts or footage you are permitted to capture, edit, and reuse. Review the platform's terms alongside any permission from a creator.

MIT licensed.
