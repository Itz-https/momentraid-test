# Run MomentRaid always-on (free)

MomentRaid records and uploads only while it is running. A Codespace sleeps, so for hands-off use run it on a laptop or PC that stays on, and open the dashboard from your iPad or iPhone.

You need: a laptop or PC left on and plugged in, your finished `.env`, and free accounts for Docker Desktop and Tailscale.

## 1. Set up the computer (once)

1. Install **Docker Desktop** from docker.com and open it. In its settings, tick **Start Docker Desktop when you sign in**.
2. Download your repository: on GitHub tap **Code → Download ZIP**, unzip it, or run `git clone` if you use Git there.
3. Copy `.env.example` to a new file named `.env` in that folder, and fill in your keys (Twitch, Gemini, YouTube). Keep `.env` private.
4. Stop the computer sleeping while plugged in:
   - **Windows:** Settings → System → Power → Screen and sleep → set "When plugged in, put my device to sleep after" to **Never**.
   - **Mac:** System Settings → Battery → Options → turn on **Prevent automatic sleeping on power adapter when the display is off**.
   - Closing the lid usually sleeps a laptop. Leave it open, or change the lid setting.

## 2. Start it

In a terminal inside the folder, run:

```
docker compose up -d --build
```

Open http://127.0.0.1:8000 on that computer. It now restarts itself after a crash or reboot (once Docker Desktop is open). Your watchlist, recordings and clips live in a Docker volume, so updating does not delete them.

To stop it: `docker compose down`. To update after new code: `git pull` (or download the new ZIP), then run the `up -d --build` line again.

## 3. Open it from your iPad or iPhone

The dashboard has no password, so never forward a port to the internet. Use Tailscale, which makes a private link only your own devices can open.

1. On the computer, install **Tailscale** from tailscale.com and sign in.
2. On the iPad and iPhone, install the **Tailscale** app from the App Store and sign in with the same account.
3. On the computer, run `tailscale serve --bg 8000`. If it says HTTPS is not enabled, open the link it prints, tap Enable, and run the command again.
4. It prints an address like `https://your-computer.your-tailnet.ts.net`. Open it in Safari on the iPad, and use **Share → Add to Home Screen** for an app icon.

## 4. Check it works

1. On the dashboard, open **Settings** and confirm YouTube says Connected.
2. Add a creator who is live and tap **Check now**. The card should show Recording within a couple of minutes.
3. Restart the computer. Open Docker Desktop and wait a minute. The dashboard should come back by itself.

## Limits to know

- If the computer is off, asleep or offline, nothing records.
- If you give the laptop back, MomentRaid stops and the data on it goes too. Upload clips you want to keep first.
- YouTube channel recording is blocked from some networks, and Twitch is the tested one.
