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
