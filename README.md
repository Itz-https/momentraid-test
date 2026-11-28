# MomentRaid Live

MomentRaid records livestreams and turns highlights into vertical clips on your own computer. Add a Twitch or YouTube creator whose footage you have permission to use, then leave the app running while they stream. Review the clips as they come in, add subtitles, and download an MP4 for Reels or Shorts. You can also upload to YouTube from the dashboard.

![MomentRaid Watchlist with a Twitch recording, an offline creator, and recent clip activity](docs/watchlist.jpg)

*The screenshots show the app with sample data.*

## Install

You’ll need Python 3.11 or newer and FFmpeg with `ffprobe` and `libx264`. Install FFmpeg with `brew install ffmpeg` on macOS, `winget install Gyan.FFmpeg` on Windows, or `sudo apt install ffmpeg` on Debian or Ubuntu.

From the project folder, create a virtual environment.

```sh
python -m venv .venv
```

Activate it with `source .venv/bin/activate` on macOS or Linux, or `.venv\Scripts\Activate.ps1` in Windows PowerShell. Copy `.env.example` to `.env` if you’re setting up MomentRaid for the first time. If you already have a `.env`, add any new entries to that file. Keep it private.

```sh
python -m pip install -r requirements.txt
python app.py
```

Open MomentRaid on the computer running it. [Local dashboard](http://127.0.0.1:8000) · [iPad quick start](IPAD_QUICKSTART.md)

### Run with Docker

Set up `.env` in the project folder, then start the included Compose service.

```sh
docker compose up -d --build
```

The dashboard is available on port 8000 on the host. The Compose volume keeps the watchlist, recordings, and clips between restarts. Leave the host awake and connected during a broadcast. [Run always-on and connect from an iPad](docs/ALWAYS_ON.md)

## Monitor a creator

Set the credentials for the platform you want to use in `.env`, then restart MomentRaid.

| Platform | Credentials | What to enter in Watchlist |
| --- | --- | --- |
| Twitch | `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET` from the same developer app | A Twitch username or channel URL |
| YouTube | `YOUTUBE_API_KEY` from a Google Cloud project with YouTube Data API v3 enabled | An `@handle`, channel ID, channel URL, or supported YouTube video or live URL |

If you already use Codespaces Secrets for Twitch, leave both Twitch entries in `.env` empty to use those values. [Twitch Developer Console](https://dev.twitch.tv/console/apps) · [Google Cloud Console](https://console.cloud.google.com/)

1. Open **Watchlist → Add creator** and enter the creator.
2. Confirm you have permission to record and reuse the footage, then choose **Start monitoring**.
3. Use **Check now** if they’re already live. **Recording** appears once video starts arriving.

Twitch is checked about every two minutes and YouTube about every 20 minutes. YouTube checks count against your Data API quota. A YouTube channel can be detected as live even if playback returns `LOGIN_REQUIRED` from the machine running MomentRaid. Twitch is a good first test if you’re setting up in Codespaces. [YouTube API quotas](https://developers.google.com/youtube/data/determine_quota_cost)

## Follow activity and find clips

**Watchlist → Activity** shows capture and editing updates in your device’s time zone. The first recording segment takes about two minutes by default. Change the target with `LIVE_SEGMENT_SECONDS`. Clips can appear while the stream is still live, as the selected mode finds and exports highlights.

Open **Recording jobs** to see details or stop a capture. Stopping also pauses monitoring for that creator. Resume monitoring and choose **Restart capture** to record the same broadcast again. **Pause** and **Remove** keep clips you’ve already saved.

## Save and edit clips

**Clip Library** is where you preview and download 720 × 1280 MP4s. Each clip shows when it was saved and where it starts in the source recording. **Save** marks it for later. Use **Select clips** to save or delete several at once. **Source videos** lists finished recordings you can remove to reclaim space.

![Clip Library with three sample clips, source timestamps, and download buttons](docs/clip-library.jpg)

Open **Edit clip** to add subtitles at the playhead, import an SRT, or generate subtitles with Whisper on the host. The first transcription downloads the speech model. Edit the text, time range, and color of each subtitle, and drag the subtitle in the preview to move it up or down.

Select **Save edited MP4** to render your changes. **Download MP4** then serves the edited version. Rendering subtitles requires FFmpeg’s `ass` filter.

![The clip editor with a vertical preview and subtitle timing and color controls](docs/clip-editor.jpg)

## Frame the facecam and gameplay

1. In **Add creator** or **Clip settings**, load a live or captured frame. You can also use a saved image or video with the same framing.
2. Choose **Stack · large facecam** for a facecam above gameplay, **Overlay · small facecam** for a corner facecam, or **Full video** for a stream without a facecam.
3. Choose **Set facecam** and draw a rectangle around the camera in the source frame. Move or resize the box to fit. Choose **Gameplay** to draw a separate game crop, or keep the full gameplay view.
4. In the **Vertical clip preview**, drag either panel to reposition it. Use the mouse wheel or pinch to zoom. Save the settings to apply them to future clips.

## Twitch chat reactions

In a Twitch creator’s **Clip settings**, select **Connect Twitch chat**, enter the displayed code on Twitch, then choose **Finish connection**. Enable **Use Twitch chat reactions** and save.

MomentRaid looks for bursts of laughter, surprise, or requests to clip from several different viewers. It compares activity with that chat’s usual pace and saves footage from before and after the burst. Most chat clips are about 35 seconds. In **Settings → Chat detection**, you can include your own action words, look for any burst of chat activity, or adjust whether louder audio and big changes on screen can also trigger clips.

Chat-based highlight detection runs locally. With a Gemini key configured, automatic YouTube captions can still send clips to Gemini. Set the automatic caption limit to **0** under **Settings → Captions** to turn off automatic captioning.

To tune the detector on your own streams, set `SAVE_CHAT_LOG=true`. This saves chat text and hashed viewer IDs in the local recording folder. Replay a log with `python replay_chat.py data/recordings/<job_id>/chat.jsonl`.

## Optional Gemini review

Set `GEMINI_API_KEY` in `.env` and restart MomentRaid. Open **Settings → Gemini setup and status** to test the connection or run a video review test. The video test uses a short generated clip and counts against your Gemini quota. [Google AI Studio](https://aistudio.google.com/api-keys)

Enable **Use Gemini to help rank highlights** in a creator’s clip settings when you have permission to share their footage with Google. MomentRaid uses local audio and motion to shortlist excerpts, then asks Gemini to look for a moment with a setup and payoff. A completed segment can produce one 25–45 second highlight. Segments without a suitable moment are skipped.

`QUALITY_MAX_WINDOWS` defaults to 20 review windows per broadcast. The recorder keeps running when that budget is reached. You can set the primary and backup models with `QUALITY_MODEL` and `QUALITY_FALLBACK_MODEL`. Review progress and errors appear in **Activity**.

## YouTube Shorts captions

Open a clip’s **YouTube Shorts caption** section to write a title and description or select **Write with AI**. With a Gemini key configured, clips at or above `AUTO_CAPTION_MIN_SCORE` can also get a caption automatically. The default score is 0.6 and the default daily caption limit is 10.

The default caption mode sends a short video preview with audio to Gemini. In **Settings → Captions**, **Text only** uses a local transcript and sends the text with clip context. These captions are YouTube metadata. Use **Edit clip** to put subtitles on the video itself.

## YouTube upload

1. In Google Cloud, enable **YouTube Data API v3**. Configure the OAuth consent screen and add your Google account as a test user if the app is in Testing.
2. Create an OAuth client of type **TVs and Limited Input devices**. Add `YOUTUBE_CLIENT_ID` and `YOUTUBE_CLIENT_SECRET` to `.env` and restart MomentRaid.
3. Open **Settings → YouTube upload → Connect YouTube**. Open the Google link, enter the code, and choose the account with your YouTube channel.
4. Pick **Upload videos as** in MomentRaid. Open a clip, check the title and description, then choose **Approve & upload**. The clip card links to the video when the upload finishes.

Uploads default to **Private**. The saved dashboard selection takes precedence over `YOUTUBE_PRIVACY` in `.env` for future uploads. Check YouTube Studio for the status of existing uploads. [Google Cloud Console](https://console.cloud.google.com/) · [YouTube Studio](https://studio.youtube.com/)

**Auto-upload strong clips** is off by default. It can upload an eligible clip as soon as its Gemini caption is ready, subject to the score and daily limits. Leave auto-upload off to review each clip before posting.

**Settings → Every upload** can add hashtags and locally generated subtitles. Turn automatic upload subtitles off for clips you’ve already subtitled in the editor. **Settings → Logo** lets you place a watermark on the uploaded copy.

## Storage and troubleshooting

Exports live in `data/clips/`. Source video and logs are in `data/recordings/<job_id>/`. Clip Library shows free disk space. **Delete source video** removes a finished recording and keeps its exported clips. In **Settings → Storage**, you can also set an expiry for rejected clips. Clips marked **Saved** are kept by that cleanup.

- **A capture won’t start.** Check `recorder.log` for the playback or connection error.
- **A recording starts but a clip never appears.** Look in **Activity** and `live_processing.log` for the outcome of highlight selection or rendering.
- **Twitch footage freezes or skips.** If `recorder.log` reports missing segments, try **720p30** in **Settings → Recording** for the next capture.
- **Storage is low.** Remove finished sources or set `MOMENTRAID_DATA_DIR` to a drive with more room. Set `DELETE_SOURCE_AFTER_EXPORT=true` if you want to remove completed sources automatically after an export.

Classic automatic jobs target up to five clips by default. Adjust this with `CLIPS_PER_STREAM`. The example environment file also lists storage limits and optional Telegram notifications. [Configuration reference](.env.example)

The dashboard has no login screen. Use it locally or through a private connection, and keep Codespaces port 8000 private. Credentials and connection tokens belong in the private `.env` and data directory.

## Development

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

The tests use a temporary data directory. GitHub Actions installs FFmpeg and runs the suite.

## License

MomentRaid is released under the [MIT License](LICENSE).

The clip screenshots use cropped footage from *Sintel* © Blender Foundation. [Film](https://durian.blender.org/about/) · [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/)
