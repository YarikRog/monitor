"""Observe official civil UkraineAlarm callbacks without publishing anything.

Run only as a separate service. No Telegram credentials or send path.
"""
import hashlib
import hmac
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import re
import sqlite3

MAX_BODY = 256 * 1024
MAX_GROUPS = 1000
REASONS = {"accepted", "duplicates", "out_of_order", "conflicts",
           "ignored", "invalid", "missing_level"}


def parse_time(value):
    if not isinstance(value, str) or len(value) > 50:
        raise ValueError("missing or invalid timestamp")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("timestamp has no timezone")
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def normalize(body, scope):
    """Accept the documented region object, or a bounded list of those objects."""
    groups = body if isinstance(body, list) else [body]
    if not groups or len(groups) > MAX_GROUPS:
        raise ValueError("invalid region count")
    events = []
    seen = set()
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError("invalid region")
        region_id = str(group.get("regionId", ""))
        if not re.fullmatch(r"[0-9]{1,12}", region_id):
            raise ValueError("invalid region id")
        if region_id not in scope:
            continue
        if region_id in seen:
            raise ValueError("duplicate region in payload")
        seen.add(region_id)
        alerts = group.get("activeAlerts")
        if not isinstance(alerts, list) or any(
            not isinstance(alert, dict) or not isinstance(alert.get("type"), str)
            for alert in alerts
        ):
            raise ValueError("invalid activeAlerts")
        active = False
        levels = set()
        for alert in alerts:
            if alert["type"].upper() != "AIR":
                continue
            active = True
            entries = alert.get("activeAlertLevels")
            if entries is None:
                continue
            if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
                raise ValueError("invalid activeAlertLevels")
            levels.update(str(entry.get("alertLevel")).lower() for entry in entries)
        level = next((x for x in ("red", "yellow") if x in levels), None)
        events.append((region_id, parse_time(group.get("lastUpdate")), active, level))
    return events


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=5)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS region_state (
                region TEXT PRIMARY KEY, event_at TEXT NOT NULL, fingerprint TEXT NOT NULL)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS counters (
                name TEXT PRIMARY KEY, value INTEGER NOT NULL)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS metadata (
                name TEXT PRIMARY KEY, value TEXT NOT NULL)""")

    def _increment(self, name):
        if name not in REASONS:
            raise ValueError("invalid counter")
        self.db.execute("""INSERT INTO counters VALUES (?,1)
            ON CONFLICT(name) DO UPDATE SET value=value+1""", (name,))

    def invalid(self):
        with self.db:
            self._increment("invalid")

    def record(self, events):
        result = []
        with self.db:
            if not events:
                self._increment("ignored")
            for region, stamp, active, level in events:
                fingerprint = hashlib.sha256(
                    json.dumps([active, level]).encode("ascii")).hexdigest()
                old = self.db.execute(
                    "SELECT event_at, fingerprint FROM region_state WHERE region=?", (region,)
                ).fetchone()
                if old and stamp <= old[0]:
                    reason = ("out_of_order" if stamp < old[0] else
                              "duplicates" if fingerprint == old[1] else "conflicts")
                    self._increment(reason)
                    result.append(reason)
                    continue
                self.db.execute("""INSERT INTO region_state VALUES (?,?,?)
                    ON CONFLICT(region) DO UPDATE SET
                    event_at=excluded.event_at, fingerprint=excluded.fingerprint""",
                                (region, stamp, fingerprint))
                self._increment("accepted")
                if active and level is None:
                    self._increment("missing_level")
                    result.append("missing_level")
                else:
                    result.append("accepted")
                self.db.execute("""INSERT INTO metadata VALUES ('last_accepted_at',?)
                    ON CONFLICT(name) DO UPDATE SET value=excluded.value""",
                                (datetime.now(timezone.utc).isoformat(),))
        return result

    def status(self):
        return {
            "mode": "shadow",
            "counters": dict(self.db.execute("SELECT name,value FROM counters")),
            "last_accepted_at": next((v for (v,) in self.db.execute(
                "SELECT value FROM metadata WHERE name='last_accepted_at'")), None),
        }


def make_handler(scope, secret, journal):
    prefix = "/ukrainealarm/" + secret

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, *_args):
            # Never disclose the callback URL, provider payload or credentials.
            pass

        def respond(self, code, body=None):
            payload = b"" if body is None else json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def authorized(self, path):
            return hmac.compare_digest(self.path.encode("utf-8"), path.encode("utf-8"))

        def do_GET(self):
            if self.path == "/healthz":
                self.respond(200, {"mode": "shadow"})
            elif self.authorized(prefix + "/status"):
                self.respond(200, journal.status())
            else:
                self.respond(404)

        def do_POST(self):
            if not self.authorized(prefix):
                self.respond(404)
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 < length <= MAX_BODY:
                    raise ValueError("invalid length")
                data = self.rfile.read(length)
                if len(data) != length:
                    raise ValueError("incomplete request")
                events = normalize(json.loads(data), scope)
                result = journal.record(events)
            except (ValueError, TimeoutError, RecursionError):
                try:
                    journal.invalid()
                except sqlite3.Error:
                    self.respond(503)
                    return
                print("UA_WEBHOOK_SHADOW invalid_payload", flush=True)
                self.respond(400)
                return
            except sqlite3.Error:
                print("UA_WEBHOOK_SHADOW storage_error", flush=True)
                self.respond(503)
                return
            if result:
                print("UA_WEBHOOK_SHADOW " + ",".join(sorted(set(result))), flush=True)
            self.respond(200, {"ok": True})

    return Handler


def main():
    secret = os.environ.get("UKRAINE_ALARM_WEBHOOK_SECRET", "")
    scope = frozenset(filter(None, os.environ.get("UKRAINE_ALARM_SHADOW_REGION_IDS", "").split(",")))
    path = os.environ.get("UKRAINE_ALARM_SHADOW_DB", "")
    if (not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", secret) or not scope or not path
            or any(not re.fullmatch(r"[0-9]{1,12}", region) for region in scope)):
        raise SystemExit("Set a strong webhook secret, explicit civil region IDs, and journal path.")
    journal = Journal(path)
    with HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))),
                    make_handler(scope, secret, journal)) as server:
        print("UA_WEBHOOK_SHADOW ready (no Telegram publishing)", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
