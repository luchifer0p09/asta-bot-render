#!/usr/bin/env python3
"""
Companion pinger for Render free hosting (second account).

Keeps the Asta bot service awake by pinging its health endpoint every
5 minutes. Sleep window is DISABLED by default (SLEEP_HOURS=0) for
true 24/7 operation within the 750h/month free allowance (max 744h in
a 31-day month, per account). To enable a daily sleep window, set
SLEEP_START/SLEEP_HOURS identically on both services and add one
external wake-up ping (cron-job.org / UptimeRobot) at the window end.

Stdlib only — no dependencies. Binds PORT (Render web service) with a
health endpoint so the service itself can be woken by the bot/external ping.
"""
import os
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

TARGET = os.getenv("PING_URL", "")          # bot health URL, e.g. https://asta-bot.onrender.com/
INTERVAL = int(os.getenv("PING_INTERVAL_SECONDS", "300"))
SLEEP_START = os.getenv("SLEEP_START", "03:00")
SLEEP_HOURS = float(os.getenv("SLEEP_HOURS", "0"))


def _load_tz(name):
    try:
        return ZoneInfo(name)
    except Exception:
        offsets = {"Asia/Dhaka": 6, "Asia/Dacca": 6, "Asia/Kolkata": 5.5}
        return timezone(timedelta(hours=offsets.get(name, 0)))


TZ = _load_tz(os.getenv("TZ", "Asia/Kolkata"))


def in_sleep_window(now=None):
    now = now or datetime.now(TZ)
    start_h, start_m = [int(x) for x in SLEEP_START.split(":")]
    elapsed = (now.hour * 60 + now.minute - (start_h * 60 + start_m)) % 1440
    return elapsed < int(SLEEP_HOURS * 60)


def start_health_server():
    port = os.getenv("PORT")
    if not port:
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"pinger awake"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            body = b"pinger awake"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", int(port)), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[PINGER] health server on port {port}", flush=True)


def main():
    start_health_server()
    print(f"[PINGER] target={TARGET!r} every {INTERVAL}s, sleep {SLEEP_START}+{SLEEP_HOURS}h {TZ}", flush=True)
    while True:
        if not TARGET:
            print("[PINGER] WARN PING_URL not set; idle", flush=True)
        elif in_sleep_window():
            print("[PINGER] sleep window — letting bot spin down", flush=True)
        else:
            try:
                with urllib.request.urlopen(TARGET, timeout=15) as r:
                    print(f"[PINGER] pinged bot -> {r.status}", flush=True)
            except Exception as e:
                print(f"[PINGER] ping failed: {type(e).__name__}: {e}", flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
