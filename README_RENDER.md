# Asta Bot on Render Free + UptimeRobot — 24/7 within 750 hours (IST)

One Render account, one free web service (the bot), kept awake by a
free **UptimeRobot** monitor pinging its health endpoint every
5 minutes. Always-awake usage is **720h in a 30-day month / 744h in a
31-day month** — inside the 750h free allowance for that workspace.
Timezone defaults to **Asia/Kolkata (IST)**. No credit card needed
for Render free web services or UptimeRobot free monitors.

> Optional alternative (no UptimeRobot): set the bot service's own
> public URL as `PINGER_URL` in the Render dashboard — the bot then
> self-pings every 5 minutes. The two-account `render-pinger.py`
> mutual-ping design is also included in this bundle as an alternative.

## How it works

- **Bot service** binds Render's `PORT` with a health endpoint when
  `PORT` is set (no effect on phone hosting, which has no `PORT`):
  `GET /` → `200 Asta is awake`.
- **UptimeRobot** GETs `https://<your-bot>.onrender.com/` every
  5 minutes. That inbound traffic resets Render's 15-minute idle
  spin-down timer, so the service never sleeps.
- Sleep window is **disabled by default** (`SLEEP_HOURS=0`). To enable
  a daily window, set `SLEEP_START`/`SLEEP_HOURS` identically (only
  the bot service here) and point an UptimeRobot/cron ping at the
  window end instead of every 5 minutes.

## Deploy steps (you do these in the dashboards — never paste keys in chat)

### 1. Render (bot service)
1. Push this folder to a GitHub repo (or connect Render to it).
2. New → Web Service → connect repo, runtime **Docker**,
   Dockerfile = `./Dockerfile`, plan **Free**.
   Or use the blueprint: New → Blueprint → select repo (uses `render.yaml`).
3. Environment variables (dashboard only):
   `DISCORD_TOKEN`, `NVIDIA_API_KEY`, `GROQ_API_KEY`, `OWNER_USER_IDS`,
   `OWNER_USER_ID`, `TAJ_USER_ID` (real values), plus
   `TZ=Asia/Kolkata`, `SLEEP_HOURS=0`.
   Leave `PINGER_URL` unset (UptimeRobot does the pinging).
4. Wait for deploy. Logs should show:
   `[HEALTH] listening on port …` then `[Asta#0627] Asta online …`.
5. Note the bot's URL, e.g. `https://asta-bot.onrender.com`.

### 2. UptimeRobot (keep-awake monitor)
1. Create a free account at <https://uptimerobot.com>.
2. **Add New Monitor** → type **HTTP(s)**:
   - Friendly name: `Asta Bot`
   - URL: `https://<your-bot>.onrender.com/`
   - Monitoring interval: **5 minutes** (free-plan minimum)
   - Timeout: 30 seconds
   - Alert contacts: remove/disable defaults if you don't want alerts
3. Save. UptimeRobot now pings the bot every 5 minutes — inside
   Render's 15-minute idle window, so the service never spins down.
   (First ping after a spin-down takes ~1 minute to wake the service.)

### Before going live
- **Stop the phone instance first** — two instances with the same token reply twice.
- In Discord, as Grey/Taj run `/addchannel` in each channel Asta should
  listen in (Render disk is ephemeral; the SQLite allowed-channels list
  resets on redeploy/rebuild).
- Leave only this one free web service in the Render workspace, so its
  always-on hours (≤744h/month) stay the only draw on the 750h pool.

## Notes / limits

- Free services spin down after 15 min without inbound traffic and take
  ~1 minute to wake; the 5-minute UptimeRobot pings normally prevent this.
- Monthly usage when always awake: 720h (30-day month) to 744h (31-day
  month) — under the 750h allowance, with ~6h margin in long months.
  Don't run other always-on free services in the same workspace.
- Optional sleep window: set `SLEEP_START` + `SLEEP_HOURS` on the bot
  service and pause/schedule the UptimeRobot monitor accordingly
  (e.g. cron-job.org for the single wake-up ping at window end).
# FORCE_REDEPLOY_1798661287
# FORCE_REDEPLOY_1798662135
# FORCE_REDEPLOY_1798662863
