# MomentRaid Live on iPad

1. In Safari, open your MomentRaid repository and choose **Code → Codespaces**. Open a Codespace on the updated branch. If you already have a Codespace on that branch, run `git pull --ff-only`.
2. Wait for setup. In the Codespaces terminal, run `python -m pip install -r requirements.txt` and then `python app.py`.
3. In **Ports**, open port **8000** in Safari and leave its visibility **Private**.

## Try a recording

In **Create**, select a video you own. Under **Clip settings**, choose **Facecam above gameplay** and drag a rectangle around your webcam. Drag its lower-right handle to resize it. The full original frame stays below the crop. Tap **Generate clips**, then preview or download the MP4 in **Library → Clips**. The clip card shows when it was saved and its start within the source recording. **Library → Source videos** lets you remove the saved import while keeping your clips.

For a live clipping test without platform credentials, finish importing a video of at least 40 seconds and select **Watchlist → Live replay demo → Start demo**.

## Try a real stream

Set your Twitch Developer Console Client ID and Client Secret in a private `.env` file copied from `.env.example`. Restart MomentRaid, open **Watchlist → Add creator**, select **Twitch**, and enter your username or channel link. Wait for the public snapshot if the stream is live, then tap **Set facecam** and draw on the larger image. Check the **Vertical clip preview**, confirm recording permission, and tap **Start monitoring**. Keep the server running during the broadcast. [Twitch Developer Console](https://dev.twitch.tv/console/apps) · [Platform setup and optional Gemini review](README.md#monitor-a-creator)

Use **Refresh live preview** to request a newer snapshot. For YouTube, tap it to load a public thumbnail, which may be a cover. If the stream is offline or the image is unsuitable, choose **Facecam above gameplay** and use a local screenshot with the same framing. For an existing creator, use **Clip settings** to load a **Captured frame** or a public preview, then tap **Save settings**. [Facecam crop controls](README.md#set-the-facecam-crop)

YouTube playback in Codespaces can return `LOGIN_REQUIRED` even if the channel shows as live. Use Twitch for a first live test or import an authorized recording. [YouTube setup](README.md#monitor-a-creator)

For optional Gemini review, put your key in `.env`, restart the server, and use **Activity → Gemini review → Test connection**. Enable review for an authorized import or creator when you want MomentRaid to share sampled footage with Gemini. [Gemini setup](README.md#optional-gemini-review)

Closing Safari leaves the server running. Use **Stop capture** in the dashboard when needed. After downloading your clips, stop the server with Ctrl+C and stop the Codespace to avoid ongoing usage.
