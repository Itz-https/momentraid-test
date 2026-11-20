# MomentRaid Live on iPad

1. In Safari, open your MomentRaid repository and choose **Code → Codespaces**. Open a Codespace on the updated branch. If you already have a Codespace on that branch, run `git pull --ff-only`.
2. Wait for setup. In the Codespaces terminal, run `python -m pip install -r requirements.txt` and then `python app.py`.
3. In **Ports**, open port **8000** in Safari and leave its visibility **Private**.

## Try a recording

In **New clips**, select a video you own and start the job. Under **Clip settings**, pick the corner containing your webcam for **Facecam above gameplay**, or choose **Full video with blurred background**. When the job finishes, use **Clip library** to preview and download the MP4. **Source videos** can remove the saved import while keeping your clips.

For a live clipping test without platform credentials, finish importing a video of at least 40 seconds and select **Watchlist → Live replay demo → Start demo**.

## Try a real stream

Set your Twitch Developer Console Client ID and Client Secret in a private `.env` file copied from `.env.example`. Restart MomentRaid, open **Watchlist → Add creator**, select **Twitch**, and enter your username or channel link. Confirm recording permission and press **Start monitoring**. Keep the server running during the broadcast. [Twitch Developer Console](https://dev.twitch.tv/console/apps) · [Platform setup and optional Gemini review](README.md#monitor-a-creator)

YouTube playback in Codespaces can return `LOGIN_REQUIRED` even if the channel shows as live. Use Twitch for a first live test or import an authorized recording. [YouTube setup](README.md#monitor-a-creator)

Closing Safari leaves the server running. Use **Stop capture** in the dashboard when needed. After downloading your clips, stop the server with Ctrl+C and stop the Codespace to avoid ongoing usage.
