# MomentRaid Live

Watch Twitch and YouTube creators you have permission to record. MomentRaid opens to **Watchlist** and captures supported broadcasts when it detects them. Preview and download saved vertical highlights in **Clip Library** to post yourself.

![MomentRaid Watchlist showing a sample Twitch capture and its activity timeline](docs/watchlist.jpg)

## Install

Use Python 3.11 or newer and FFmpeg with `ffprobe` and `libx264`. Install FFmpeg with `brew install ffmpeg` on macOS, `winget install Gyan.FFmpeg` on Windows, or `sudo apt install ffmpeg` on Debian or Ubuntu.

In the project folder, run `python -m venv .venv`. Activate it with `source .venv/bin/activate` on macOS or Linux or `.venv\Scripts\Activate.ps1` in Windows PowerShell.

```sh
python -m pip install -r requirements.txt
python app.py
```

Open the dashboard on the host. For Safari on an iPad, follow the private Codespaces setup. [Local dashboard](http://127.0.0.1:8000) · [iPad quick start](IPAD_QUICKSTART.md)

### Run with Docker

After configuring `.env`, build the image and use a named volume for your watchlist, recordings, and clips.

```sh
docker build -t momentraid .
docker run --rm --env-file .env -e MOMENTRAID_HOST=0.0.0.0 -e PORT=8000 \
  -e MOMENTRAID_DATA_DIR=/data -p 127.0.0.1:8000:8000 -v momentraid-data:/data momentraid
```

For hands-off use on a laptop or PC, follow [Run always-on](docs/ALWAYS_ON.md), which uses `docker compose up -d --build` and Tailscale for iPad access.

To keep it running without a terminal, replace `--rm` with `-d --restart unless-stopped --name momentraid`. Docker then starts it after a reboot until you run `docker stop momentraid`. Docker Desktop must be set to start at login. A sleeping laptop stops recording, so turn off sleep while plugged in.

## Monitor a creator

Copy `.env.example` to `.env`. Set credentials for the platform and restart MomentRaid. Keep your `.env` private.

- **Twitch** — Register a developer app and set `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET`. When both values are set in `.env`, MomentRaid uses that pair during startup. A setup using Codespaces Secrets can leave both entries in `.env` empty. Enter a username or channel URL. MomentRaid checks about every two minutes. [Twitch Developer Console](https://dev.twitch.tv/console/apps)
- **YouTube** — Enable YouTube Data API v3 and set `YOUTUBE_API_KEY`. Enter an `@handle`, channel ID, channel URL, or a supported YouTube video or live URL. A video link resolves to its creator. Google’s default quota is 100 `search.list` calls per project per day in a dedicated quota bucket. At the 20-minute interval, one continuously monitored channel can use about 72 searches a day. Manual checks share that quota. [Google Cloud Console](https://console.cloud.google.com/) · [YouTube API quota](https://developers.google.com/youtube/data/determine_quota_cost)

Open **Watchlist → Add creator**, choose the platform, confirm recording and reuse permission, and select **Start monitoring**. Use **Check now** to check a creator who is already streaming. **Recording** appears after capture receives video. Leave the server running during the stream.

MomentRaid uses Streamlink and FFmpeg for capture. YouTube may return `LOGIN_REQUIRED` in Codespaces even when live detection succeeds. If that happens, try capture with your own Twitch stream.

## Follow activity and find clips

- **Watchlist → Activity** shows recent capture, clipping, and review updates in your device’s time zone. Open **Earlier updates** for more events. The first clip can appear after a completed segment. The default target is about 120 seconds from recording start, and keyframe spacing and processing can add time.
- **Clip Library → Clips** previews and downloads 720 × 1280 H.264 MP4s. Each clip shows its saved time and its start in the source recording. Use **Cut list** for individual moments in a reel. **Delete clip** permanently removes the chosen export. **Source videos → Delete source video** removes a finished job’s saved source and keeps its exported clips.
- Open **Recording jobs** under **Watchlist → Activity** for job details and **Stop capture**. Stopping a capture also pauses the creator. To record the same live broadcast again, resume monitoring if paused, then choose **Restart capture** on the creator card. **Pause** and **Remove** in Watchlist stop active captures and keep saved clips.

Local editing can process video-only segments and use visual motion to choose clips when a recording has no audio track. This also lets the local fallback edit a saved video-only recording after capture.

## Save and edit clips

Select **Save** on a clip to find it later in **Clip Library → Saved**. Use **Select clips** to save, clear saved marks, or delete several clips at once.

Use **Edit clip** to play the vertical preview and edit subtitles. Select **Generate subtitles** to transcribe the clip locally with Whisper, or import an SRT with timestamps relative to the clip. The first transcription downloads the speech model. Seek to the moment you want, then select **Add subtitle at playhead**. Set each subtitle’s text, color, start, and end times in seconds. Select **Remove** beside a subtitle or **Clear subtitles** to remove them all. Drag the subtitle in the preview to change its height.

Select **Save edited MP4** to render the preview. Subtitle export requires FFmpeg with the `ass` filter. **Download MP4** serves the saved edit, and **Edit clip** opens the original export with its saved settings.

## Frame the facecam and gameplay

1. In **Watchlist → Add creator**, enter a Twitch handle or link. If the creator is live, you can open the drawing area with **Set facecam** on the snapshot. For an existing creator, open **Clip settings** to load a captured or live frame. Open **Use a saved image or video** if you need a screenshot or recording with the same layout.
2. Under **Vertical layout**, choose **Stack · large facecam** to fill the top with the facecam and the lower panel with gameplay. **Overlay · small facecam** places the camera in the upper right above a larger game view, with softened gameplay behind both. Use **Full video** for footage without a facecam.
3. In **Edit crop**, choose **Facecam** and draw a rectangle around the camera. Drag the rectangle to move it or use its lower-right handle to resize. Choose **Gameplay** to optionally frame the game area. **Use full gameplay** clears that selection. Without a gameplay selection, Stack centers the source to fill its game panel and Overlay fits the full source in its main game view.
4. In **Vertical clip preview**, drag the facecam or gameplay panel to place it. Use a mouse wheel or pinch over either panel to zoom its contents. Select **Start monitoring** for a new creator or **Save settings** for an existing creator. The settings apply to future clips, including upcoming segments of a running capture.

## Twitch chat reactions

Open a Twitch creator’s **Clip settings**, choose **Connect Twitch chat**, and enter the displayed code on Twitch. Allow the chat read permission, then select **Finish connection**. Select **Use Twitch chat reactions** and save. You can choose this mode when adding a creator too.

MomentRaid looks for laughter and surprise from at least four distinct viewers in six seconds, with a higher threshold when chat is already busy. Three different viewers asking to clip the moment can also trigger an export. Watchlist shows whether chat is connected, how many messages arrived, and how the latest reaction window compares with the current threshold. MomentRaid uses the recorder’s media position to look back before the burst and keep the reaction afterward. Most exports are 35 seconds, including clips that cross a recording segment boundary. Shorter clips can be 25–35 seconds near the end of a broadcast. Exports appear in **Clip Library** with the reaction count and recording timestamp.

The burst threshold adapts to each chat: usual reactors plus three times the normal wobble, so random fluctuation in a mid-size chat does not cut clips. A burst that keeps growing within one 35-second clip stays a single clip, scored by its peak (`0`–`1`, shown as the clip score).

**Tune it on your own streams.** Set `SAVE_CHAT_LOG=true` to save each stream's chat to `chat.jsonl` in its recording folder (hashed user IDs and message text, local only). Then run `python replay_chat.py data/recordings/<job>/chat.jsonl` to list where clips would be cut, compare with the recording, and adjust the constants at the top of `chat_highlights.py`.

Chat mode clips locally and uses zero Gemini calls. Switch back to **Use Gemini to help rank highlights** in a creator’s settings for video review. The chat connection uses read-only access and stores its token privately with the app data. MomentRaid keeps reaction counts for clips and live viewer IDs only in memory, unless you opt in to the tuning log below. [Twitch chat subscriptions](https://dev.twitch.tv/docs/eventsub/reference/chat/#channel-chat-message)

## YouTube Shorts captions

Gemini watches and listens to the clip, then writes a Shorts title (max 100 characters), a description and hashtags about what actually happens. It also uses the creator's saved profile, the game on screen and trending hashtags. The description always credits the source stream.

In **Clip Library**, expand **YouTube Shorts caption** on a clip. Tap **Write with AI** to write or rewrite it, edit the text, then **Approve** or **Reject**. Nothing is uploaded yet; approval only marks the clip ready. Clips scoring at least `AUTO_CAPTION_MIN_SCORE` (default 0.6) are captioned automatically; weaker ones wait for the button, so Gemini quota is spent on good clips only. This needs `GEMINI_API_KEY` in `.env`. If Gemini fails (quota, network), the real reason is shown and no placeholder caption is saved.

To save quota, a creator is researched once and the profile is reused for 30 days; trending hashtags are looked up once a day per creator and game. Trending tags use Gemini's Google Search tool; if your key does not allow it, the caption still works and says trending tags were unavailable. If Gemini does not recognise a creator it is told not to guess, so edit the caption for small creators. Clips are 9:16, under 60 seconds, H.264 (720×1280).

## YouTube upload

Tap **Approve & upload** on a clip. If it has no caption yet, Gemini writes one first, then it uploads. Choose **Upload videos as** Private, Unlisted or Public in **Settings**; it applies to manual and auto-upload. Private is the default, so nothing goes public until you pick it.

One-time setup:
1. In [Google Cloud Console](https://console.cloud.google.com) create a project and enable **YouTube Data API v3**.
2. Under **OAuth consent screen** choose External, then add your own Google account as a test user.
3. Under **Credentials** create an **OAuth client ID** of type **TVs and Limited Input devices**.
4. Put its ID and secret in `.env` as `YOUTUBE_CLIENT_ID` and `YOUTUBE_CLIENT_SECRET`, then restart MomentRaid.
5. Open **YouTube upload** in the settings panel, tap **Connect YouTube**, open the address shown on any device, enter the code and approve.

The sign-in needs no redirect address, so it works in Codespaces and on an iPad. It asks for YouTube's broad `youtube` permission because the narrower upload-only one is not allowed for this sign-in type. The login is saved in `data/youtube_token.txt`; keep that file private. While the Google app is in Testing status, Google may expire the login after about 7 days; if so, connect again or set the app to In production. The Google account needs a YouTube channel. If YouTube reports the daily upload limit, wait a day.

**Auto-upload (off by default).** After connecting, tick **Auto-upload strong clips** in the same panel. Clips that get a Gemini caption and score at least your minimum upload by themselves, using the same Upload-as choice, up to your daily maximum. Review them in YouTube Studio and publish the good ones. Clips below `AUTO_CAPTION_MIN_SCORE` never get a caption, so they never auto-upload. Untick the box to stop.

**Cheaper captions.** In **Settings → Captions**, choose **Text only (saves Gemini)**. Gemini then gets the creator, the chat reaction and a local transcript of what was said, not the video, and uses the lighter fallback model. It costs far fewer tokens but can't see what happens on screen. The first text-only caption downloads the speech model, so it is slower once.

**Logo / watermark.** In **Settings → Logo**, upload a PNG, JPG or WebP, drag it onto the vertical preview, and set its size, opacity and shape (square, rounded, circle). Tick **Put this logo on every YouTube upload** and tap **Save logo**. The logo is added to a copy of each clip as it uploads, so saved clips and downloads stay clean.

**Chat detection.** In **Settings → Chat detection** choose what counts as an exciting moment: laughing and shock (the default), plus action words you list (for games like GTA where chat shouts "rob him" or "get the car"), or any chat spike. The same safeguards apply: a clip needs many different people at once, far above normal chat, and commands starting with `!` never count. It applies from the next recording. To tune it on real chat, set `SAVE_CHAT_LOG=1`, then run `python replay_chat.py data/recordings/<job>/chat.jsonl`.

**Storage.** In **Settings → Storage**, set "Delete rejected clips after" a number of days (0 = never). Clips you tap Reject on are deleted, video file included, once that many days pass. Saved clips are never deleted, and changing your mind before the time is up keeps the clip. Clips rejected before this feature existed are kept.

## Optional Gemini review

Create a Gemini API key, set `GEMINI_API_KEY` in your private `.env`, and restart MomentRaid. `QUALITY_MODEL` defaults to `gemini-3.8-flash`. In **Watchlist → Activity → Gemini setup and status**, **Test connection** checks model access. **Test video review** sends a six-second generated clip and reports which model can analyze it. The video test uses Gemini API quota. [Get a Gemini API key](https://aistudio.google.com/api-keys)

Enable **Use Gemini to help rank highlights** in the creator’s clip settings only with permission to share their footage with Google. API charges and quotas can apply. **Key configured** means the server has a key. **Activity** shows the result of footage review.

For live captures, MomentRaid uses local audio and motion to shortlist up to 40 seconds per completed segment. Gemini reviews those excerpts at one frame per second with audio. If it spots a promising moment, it checks up to 55 continuous seconds around it at two frames per second and chooses the start and end of a **25–45 second Reel**. The cut must keep the setup, action, and payoff. It needs visual evidence and a short quote when speech matters. MomentRaid renders at most one verified clip per segment from the original footage. If the segment has no complete moment in that range, MomentRaid skips it.

`QUALITY_MAX_WINDOWS` defaults to 20 review windows per broadcast. Each window normally uses up to two Gemini calls. MomentRaid retries a transient failure once per call, so a window can use up to four calls. Live review uses Gemini 3.5 Flash-Lite as its default backup. When the backup succeeds, it handles the next requests for that capture for up to five minutes before MomentRaid tries the primary again. Set `QUALITY_FALLBACK_MODEL` to choose another Gemini backup, or set it to an empty value to disable the backup. **Watchlist → Activity** shows retries and review errors. When the window cap is reached, capture continues and Gemini review pauses. Leave the Gemini option unchecked to select clips locally.

## Storage and troubleshooting

Exports are in `data/clips/`. The saved live video and logs are under `data/recordings/<job_id>/`. Capture starts after detection, so the saved video can begin partway through a broadcast. Check `recorder.log` for capture failures and `live_processing.log` for editing or review errors. Adjust the segment target with `LIVE_SEGMENT_SECONDS` (30–600 seconds) and the storage location with `MOMENTRAID_DATA_DIR`. Optional Telegram alerts require both `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

Clip Library shows available disk space. The library can hold as many clips as the disk can store. Twitch chat mode spaces accepted moments at least 35 seconds apart. Classic auto jobs target up to five clips by default, configurable from one to twelve with `CLIPS_PER_STREAM`. Uploads wait in a queue while an upload is being edited. Recording continues while exports wait for the shared render slot.

Finished source recordings usually take the most space. Delete them under **Source videos** to free space and keep your exports. An edited clip stores its original and its latest rendered edit. `MIN_FREE_DISK_MB` defaults to 256 MiB and is checked before uploads, before and during capture, and before joining segments. On startup MomentRaid recovers playable segments from interrupted captures when space permits. It can also recover clips for local-mode jobs with zero prior exports.

Set `DELETE_SOURCE_AFTER_EXPORT=true` in `.env` to automatically remove the source of a completed job once it has a saved clip. The default keeps source recordings.

Activity keeps up to 5,000 recent events in the local SQLite database. The timeline may omit older events or steps recorded while the database was unavailable.

Keep Codespaces port 8000 **Private**. Codespaces can suspend and incur charges. MomentRaid has no login system, so use an authenticated private connection for remote access. The dashboard includes a request token so controls work through forwarded ports. Reload the dashboard after restarting the server. If you use another browser client through a custom authenticated proxy, set `MOMENTRAID_PUBLIC_ORIGIN` to the proxy's exact external origin.

## Development

The test suite stores application data in a temporary directory. GitHub Actions installs FFmpeg and runs the same suite.

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

MIT licensed.


## Recording quality

Settings → Recording picks the Twitch quality used for the next recording (Best 1080p60, 720p60, 720p30, 480p). If `recorder.log` shows `Sequence gap of N segments`, the laptop or internet can't keep up with the stream and clips can freeze at the start: choose 720p 30fps.

## Every upload: hashtags and subtitles

Settings → Every upload. Hashtags you type there (for example `#gta6 #clipup`) are added to the end of every description on upload, skipping any already in it. "Burn subtitles into every upload" makes subtitles from the clip's speech on your computer (free) and sets their height with a slider. If you already added subtitles in Edit clip, turn it off or they show twice.

## Sound and motion detection

Besides chat, a clip can also start from the stream getting much louder, or the picture changing a lot. Both are compared with that stream's own usual level, so a loud streamer is not constantly clipped. No AI is used, only ffmpeg on your computer. When chat, sound and picture agree on one moment, that clip scores higher. Turn each off in Settings → Chat detection. Automatic Gemini captions are capped per day in Settings → Captions.
