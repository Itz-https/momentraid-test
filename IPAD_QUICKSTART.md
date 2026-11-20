# MomentRaid Live on iPad

Use Safari for the dashboard and a private GitHub Codespace for the Python server, FFmpeg, and storage. You can try the upload editor and saved-video live demo before configuring platform credentials.

## Start the dashboard

1. Open your MomentRaid repository in Safari. Select **Code → Codespaces** and open your existing Codespace or create one from the branch that contains the updated app.
2. Wait for the dev container to install FFmpeg and Python dependencies. If using an existing Codespace, pull the current branch and run `python -m pip install -r requirements.txt`.
3. In the Codespaces terminal, run `python app.py`.
4. In the **Ports** tab, open port **8000** in Safari. Make sure its visibility is **Private**.

## Try a video you own

1. In **Instant Short maker**, choose **Auto highlight reel** and select an MP4 of at least 40 seconds. Confirm your editing rights, start the job, and keep Safari open until the upload reaches 100%.
2. When the job shows **Done** in **Processing activity**, open **Your clip library** to preview and download the MP4. Use **Download selected moments** if you want the timestamps.
3. Try **Choose exact moment** to trim a specific 3–90 second range. Use **Classic auto clips** for separate audio-based highlights.
4. Select **Try live clip demo (saved video)** to replay your completed upload through the live editor. The demo uses your existing footage and saves real MP4 clips as its simulated stream runs.

## Try a real Twitch stream

1. Register a Twitch developer app for your Client ID and Client Secret. [Twitch Developer Console](https://dev.twitch.tv/console/apps)
2. In the Codespace, copy `.env.example` to `.env` if you haven't already done so. Enter `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET` there. Keep the values in the private `.env` file.
3. Stop the running server with Ctrl+C, run `python app.py` again, and refresh the private port in Safari.
4. Select **Twitch** in **Add a creator**, paste a channel URL or enter a username, and confirm recording and reuse permission. Select **Start monitoring creator**. You can use **Check live status now** when your broadcast starts.
5. Leave MomentRaid running while it captures and renders. At the default settings, the first export can start about two minutes after capture begins. Rendering adds more time.

YouTube monitoring also works with a YouTube Data API key. Capture from a Codespace can be blocked by YouTube with `LOGIN_REQUIRED` even when the channel shows as live. Try Twitch first or upload an authorized recording if YouTube capture fails. [YouTube setup](README.md#monitoring-on-youtube)

## Stop or shut down

Use **Pause** or **Remove** in the watchlist to stop monitoring and request a stop for active recordings. You can also select **Stop recording** or **Cancel processing** from **Processing activity**. Saved clips remain available.

Closing Safari leaves the server running. Download the clips you want, stop the server with Ctrl+C, and stop the Codespace in GitHub when you're finished. Codespaces can suspend and may use paid compute or storage beyond your allowance. [GitHub billing](https://github.com/settings/billing)
