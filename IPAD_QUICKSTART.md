# MomentRaid Live on iPad

1. In Safari, open your MomentRaid repository and choose **Code → Codespaces**. Open a Codespace on the updated branch. If you already have a Codespace on that branch, run `git pull --ff-only`.
2. Wait for setup. In the Codespaces terminal, run `python -m pip install -r requirements.txt` and then `python app.py`.
3. In **Ports**, open port **8000** in Safari and leave its visibility **Private**.

## Try a real stream

Set your Twitch Developer Console Client ID and Client Secret in a private `.env` file copied from `.env.example`. Restart MomentRaid, open **Watchlist → Add creator**, select **Twitch**, and enter your username or channel link. Wait for the public snapshot if the stream is live, then tap **Set facecam** and draw on the larger image. Check the **Vertical clip preview**, confirm recording permission, and tap **Start monitoring**. Keep the server running during the broadcast. [Twitch Developer Console](https://dev.twitch.tv/console/apps) · [Platform setup and optional Gemini review](README.md#monitor-a-creator)

Choose **Stack · large facecam** for a large camera panel above gameplay, or **Overlay · small facecam** for a smaller camera in the upper right. Under **Edit crop**, draw the **Facecam** rectangle and optionally draw a **Gameplay** rectangle. The vertical preview shows the framing before you save.

Use **Refresh live preview** for a newer snapshot or a public YouTube thumbnail, which may show a cover. If the image is unsuitable, choose a local screenshot with the same framing. For an existing creator, open **Clip settings** to load a **Captured frame** or a public preview, then tap **Save settings**. [Framing controls](README.md#frame-the-facecam-and-gameplay)

YouTube playback in Codespaces can return `LOGIN_REQUIRED` even if the channel shows as live. If it does, try capture with your own Twitch stream. [YouTube setup](README.md#monitor-a-creator)

## Follow recording and clips

In **Watchlist**, check **Live activity timeline** and wait for the first completed segment. Allow about two minutes from when recording begins, plus time to review and export. Use **Clip Library → Clips** to preview and download highlights or **Source videos** to remove a saved recording and keep its clips. Check `recorder.log` or `live_processing.log` in the job’s recording folder if it fails.

For Twitch chat clips, open a creator’s **Clip settings** and tap **Connect Twitch chat**. Enter the code on Twitch, approve chat access, then tap **Finish connection**. Select **Use Twitch chat reactions** and save. [Chat clipping setup](README.md#twitch-chat-reactions)

Gemini review is optional. Set your key in `.env`, restart, and use **Watchlist → Activity → Gemini setup and status → Test connection**. Enable review in the creator’s settings if you have permission to share their footage with Google. Gemini looks for a candidate, then checks that moment in a separate excerpt. A segment can yield one verified clip or no clip. [Gemini setup](README.md#optional-gemini-review)

Closing Safari leaves the server running. Use **Stop capture** in the dashboard when needed. After downloading your clips, stop the server with Ctrl+C and stop the Codespace to avoid ongoing usage.
