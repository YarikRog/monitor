"""Publish civil air-alert status from UkraineAlarm to the configured public channel."""
import asyncio
from datetime import datetime, timezone
import json
import urllib.error
import urllib.parse
import urllib.request

import psycopg

from admin_notifications import notify_admin

API = "https://api.ukrainealarm.com/api/v3/"
POLL_SECONDS = 65
MESSAGES = {
    True: "⚠️ Обухівська громада — повітряна тривога",
    False: "🟢 Обухівська громада — відбій повітряної тривоги",
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(request):
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=12) as response:
        return json.load(response)


def get_api(key, path):
    return request_json(urllib.request.Request(API + path, headers={
        "Authorization": key, "Accept": "application/json", "User-Agent": "ObukhivMonitor/1.0"
    }))


def resolve_scope(catalog):
    """Use the official hierarchy, requiring a unique match at each level."""
    levels = [
        ("State", {"київська область", "київська обл."}),
        ("District", {"обухівський район", "обухівський р-н"}),
        ("Community", {"м. обухів та обухівська територіальна громада",
                       "обухівська міська територіальна громада", "обухівська територіальна громада",
                       "обухівська міська громада", "обухівська громада", "обухівська тг",
                       "обухівська мтг", "м. обухів", "обухів"}),
    ]
    nodes = catalog["states"]
    scope = set()
    for kind, names in levels:
        matches = [node for node in nodes if node["regionType"] == kind
                   and " ".join(node["regionName"].lower().split()) in names]
        if len(matches) != 1 or not str(matches[0]["regionId"]).isdigit():
            raise ValueError(f"catalog lookup failed for {kind}")
        node = matches[0]
        scope.add(str(node["regionId"]))
        nodes = node.get("regionChildIds") or []
    return scope


def air_status(snapshot, scope):
    """An empty successful active-alert list is authoritative. Malformed data is not."""
    if not isinstance(snapshot, list):
        raise ValueError("invalid alert snapshot")
    active = False
    levels = set()
    for group in snapshot:
        alerts = group["activeAlerts"]
        if not isinstance(alerts, list):
            raise ValueError("invalid activeAlerts")
        for alert in alerts:
            region, kind = alert["regionId"], alert["type"]
            if not str(region).isdigit() or not isinstance(kind, str) or not kind:
                raise ValueError("invalid alert entry")
            if str(region) in scope and kind == "AIR":
                active = True
                entries = alert.get("activeAlertLevels") or []
                if not isinstance(entries, list):
                    raise ValueError("invalid alert levels")
                levels.update(str(entry.get("alertLevel")).casefold() for entry in entries)
    level = next((level for level in ("red", "yellow") if level in levels), None)
    return active, level


def post_status(token, channel, active, level, duration=None):
    message = MESSAGES[active]
    if level == "yellow":
        message = "🟡 Жовтий рівень загрози — Обухівська громада"
    elif level == "red":
        message = "🔴 Червоний рівень загрози — Обухівська громада"
    if not active and duration is not None:
        hours, minutes = divmod(duration // 60, 60)
        elapsed = f"{hours} год {minutes} хв" if hours else f"{minutes} хв"
        message += f"\n⏱ Тривалість тривоги: приблизно {elapsed}" if duration >= 60 else "\n⏱ Тривалість тривоги: менше хвилини"
    keyboard = {"inline_keyboard": [[{"text": "Мапа тривог", "url": "https://map.ukrainealarm.com/"}]]}
    data = urllib.parse.urlencode({"chat_id": channel, "text": message,
                                  "disable_web_page_preview": "true", "reply_markup": json.dumps(keyboard)}).encode()
    result = request_json(urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data))
    if result.get("ok") is not True:
        raise ValueError("unexpected Telegram response")


def apply_status(conn, channel, active, publish, level=None, observed_at=None):
    row = conn.execute("SELECT active, delivery, alert_level, started_at, duration_seconds FROM official_air_state WHERE channel_id=%s",
                       (channel,)).fetchone()
    if row is None and not active:
        conn.execute("INSERT INTO official_air_state (channel_id, active, delivery) VALUES (%s, FALSE, 'baseline')", (channel,))
        return
    if row and row[0] == active and row[2] == level and row[1] != "retry":
        return
    observed_at = observed_at or datetime.now(timezone.utc)
    started_at = None
    duration = None
    if active and row:
        started_at = row[3] if row[0] else observed_at
    elif not active and row:
        if row[0] and row[3] and observed_at >= row[3]:
            duration = int((observed_at - row[3]).total_seconds())
        elif not row[0]:
            duration = row[4]
    # Durable claim: a disconnect after Telegram accepts a post must not replay it.
    conn.execute("""INSERT INTO official_air_state (channel_id, active, delivery, alert_level, started_at, duration_seconds)
        VALUES (%s,%s,'uncertain',%s,%s,%s)
        ON CONFLICT(channel_id) DO UPDATE SET active=EXCLUDED.active, delivery='uncertain',
        alert_level=EXCLUDED.alert_level, started_at=EXCLUDED.started_at,
        duration_seconds=EXCLUDED.duration_seconds""",
        (channel, active, level, started_at, duration))
    try:
        publish(active, level, duration)
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500:
            conn.execute("UPDATE official_air_state SET delivery='retry' WHERE channel_id=%s",
                         (channel,))
        raise
    conn.execute("UPDATE official_air_state SET delivery='sent' WHERE channel_id=%s", (channel,))
    print("UKRAINEALARM official update accepted", flush=True)


class OfficialMonitor:
    def __init__(self, key, db_url, channel, token):
        self.key, self.db_url, self.channel, self.token = key, db_url, channel, token
        self.scope = None
        self.initialized = False

    def fetch(self, path):
        try:
            return get_api(self.key, path)
        except urllib.error.HTTPError as exc:
            print(f"UKRAINEALARM API {path}: HTTP {exc.code}", flush=True)
            raise

    def poll(self):
        if self.scope is None:
            self.scope = resolve_scope(self.fetch("regions"))
            # One provider request per cycle, including initialization and retries.
            print("UKRAINEALARM official territory resolved", flush=True)
            return
        with psycopg.connect(self.db_url, autocommit=True, connect_timeout=8) as conn:
            # A rolling deploy may briefly have two collectors.
            if not conn.execute("SELECT pg_try_advisory_lock(%s)", (71429186,)).fetchone()[0]:
                return
            if not self.initialized:
                conn.execute("""CREATE TABLE IF NOT EXISTS official_air_state (
                    channel_id BIGINT PRIMARY KEY, active BOOLEAN NOT NULL, delivery TEXT NOT NULL)""")
                conn.execute("ALTER TABLE official_air_state ADD COLUMN IF NOT EXISTS alert_level TEXT")
                conn.execute("""ALTER TABLE official_air_state
                    ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS duration_seconds BIGINT""")
            active, level = air_status(self.fetch("alerts"), self.scope)
            self.deliver(conn, active, level, datetime.now(timezone.utc))
        if not self.initialized:
            print("UKRAINEALARM ready: official community, district and region checked", flush=True)
        self.initialized = True
        return True

    def deliver(self, conn, active, level, observed_at):
        def publish(active, level, duration):
            post_status(self.token, self.channel, active, level, duration)

        apply_status(conn, self.channel, active, publish, level, observed_at)


async def run_official_alerts(key, db_url, channel, token):
    monitor = OfficialMonitor(key, db_url, channel, token)
    failures = 0
    reported = False
    while True:
        delay = POLL_SECONDS
        try:
            refreshed = await asyncio.to_thread(monitor.poll)
            if refreshed:
                if failures:
                    print("UKRAINEALARM recovered: official status checked", flush=True)
                    if reported:
                        await asyncio.to_thread(notify_admin,
                            "✅ Монітор: перевірку офіційного статусу UkraineAlarm відновлено.")
                failures = 0
                reported = False
        except Exception as exc:
            failures += 1
            code = getattr(exc, "code", None)
            reason = f"HTTP {code}" if code else type(exc).__name__
            if isinstance(exc, ValueError) and str(exc).startswith("catalog lookup failed for "):
                reason = str(exc)
            print(f"UKRAINEALARM check failed: {reason}", flush=True)
            if not reported and (code != 429 or failures >= 2):
                reported = await asyncio.to_thread(notify_admin,
                    f"⚠️ Монітор: помилка UkraineAlarm ({reason}). Перевірте Railway.")
            delay = POLL_SECONDS if code in (502, 503, 504) else min(300, POLL_SECONDS * failures)
            if code in (429, 503) and exc.headers is not None:
                after = exc.headers.get("Retry-After", "")
                if after.isdecimal():
                    delay = max(delay, int(after))
        await asyncio.sleep(delay)
