# MomentRaid Live on iPad

1. In Safari, open your MomentRaid repository and choose **Code → Codespaces**. Open a Codespace on the updated branch. If you already have a Codespace on that branch, run `git pull --ff-only`.
2. Wait for setup. In the Codespaces terminal, run `python -m pip install -r requirements.txt` and then `python app.py`.
3. In **Ports**, open port **8000** in Safari and leave its visibility **Private**.

## Try a recording

In **New clips**, select a video you own. Under **Clip settings**, choose **Facecam above gameplay → Manual crop**. Drag a square around your webcam in the preview, adjust it, and tap **Use this square**. The original full frame stays below the crop. Tap **Generate clips**, then preview or download the MP4 in **Clip library**. **Source videos** can remove the saved import while keeping your clips.

For a live clipping test without platform credentials, finish importing a video of at least 40 seconds and select **Watchlist → Live replay demo → Start demo**.

## Try a real stream

Set your Twitch Developer Console Client ID and Client Secret in a private `.env` file copied from `.env.example`. Restart MomentRaid, open **Watchlist → Add creator**, select **Twitch**, and enter your username or channel link. Confirm recording permission and press **Start monitoring**. Keep the server running during the broadcast. [Twitch Developer Console](https://dev.twitch.tv/console/apps) · [Platform setup and optional Gemini review](README.md#monitor-a-creator)

To frame a creator, open their **Clip settings** and load a **Captured frame** or choose a **Local reference image or video**. After drawing the square, tap **Use this square** and **Save settings**. Upcoming clips use the new crop. [Facecam crop controls](README.md#set-the-facecam-crop)

YouTube playback in Codespaces can return `LOGIN_REQUIRED` even if the channel shows as live. Use Twitch for a first live test or import an authorized recording. [YouTube setup](README.md#monitor-a-creator)

Closing Safari leaves the server running. Use **Stop capture** in the dashboard when needed. After downloading your clips, stop the server with Ctrl+C and stop the Codespace to avoid ongoing usage.
