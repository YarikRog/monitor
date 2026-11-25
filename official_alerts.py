"""Publish civil air-alert status from UkraineAlarm to the configured public channel."""
import asyncio
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import psycopg

from admin_notifications import notify_admin

API = "https://api.ukrainealarm.com/api/v3/"
POLL_SECONDS = 30
SOURCE = "Джерело: Повітряна тривога · https://www.ukrainealarm.com/"
MESSAGES = {
    True: "🔴 В Обухівській громаді діє повітряна тривога.",
    False: "🟢 Відбій повітряної тривоги для Обухівської громади.",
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


def air_active(snapshot, scope):
    """An empty successful active-alert list is authoritative. Malformed data is not."""
    if not isinstance(snapshot, list):
        raise ValueError("invalid alert snapshot")
    active = False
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
    return active


def post_status(token, channel, active):
    data = urllib.parse.urlencode({"chat_id": channel, "text": MESSAGES[active] + "\n\n" + SOURCE,
                                  "disable_web_page_preview": "true"}).encode()
    result = request_json(urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data))
    if result.get("ok") is not True:
        raise ValueError("unexpected Telegram response")


def apply_status(conn, channel, active, publish):
    row = conn.execute("SELECT active, delivery FROM official_air_state WHERE channel_id=%s",
                       (channel,)).fetchone()
    if row is None and not active:
        conn.execute("INSERT INTO official_air_state VALUES (%s, FALSE, 'baseline')", (channel,))
        return
    if row and row[0] == active and row[1] != "retry":
        return
    # Durable claim: a disconnect after Telegram accepts a post must not replay it.
    conn.execute("""INSERT INTO official_air_state VALUES (%s,%s,'uncertain')
        ON CONFLICT(channel_id) DO UPDATE SET active=EXCLUDED.active, delivery='uncertain'""",
        (channel, active))
    try:
        publish(active)
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500:
            conn.execute("UPDATE official_air_state SET delivery='retry' WHERE channel_id=%s",
                         (channel,))
        raise
    conn.execute("UPDATE official_air_state SET delivery='sent' WHERE channel_id=%s", (channel,))
    print("UKRAINEALARM channel update accepted", flush=True)


class OfficialMonitor:
    def __init__(self, key, db_url, channel, token):
        self.key, self.db_url, self.channel, self.token = key, db_url, channel, token
        self.scope = None
        self.version = None
        self.checked = 0
        self.initialized = False
        self.next_request = 0.0

    def fetch(self, path):
        # The provider also limits bursts across its endpoints during startup.
        time.sleep(max(0.0, self.next_request - time.monotonic()))
        try:
            return get_api(self.key, path)
        except urllib.error.HTTPError as exc:
            print(f"UKRAINEALARM API {path}: HTTP {exc.code}", flush=True)
            raise
        finally:
            self.next_request = time.monotonic() + 12

    def poll(self):
        if self.scope is None:
            self.scope = resolve_scope(self.fetch("regions"))
        version = self.fetch("alerts/status")["lastActionIndex"]
        if type(version) is not int:
            raise ValueError("invalid alert version")
        if version == self.version and time.monotonic() - self.checked < 300:
            return
        with psycopg.connect(self.db_url, autocommit=True, connect_timeout=8) as conn:
            # A rolling deploy may briefly have two collectors.
            if not conn.execute("SELECT pg_try_advisory_lock(%s)", (71429186,)).fetchone()[0]:
                return
            if not self.initialized:
                conn.execute("""CREATE TABLE IF NOT EXISTS official_air_state (
                    channel_id BIGINT PRIMARY KEY, active BOOLEAN NOT NULL, delivery TEXT NOT NULL)""")
            state = air_active(self.fetch("alerts"), self.scope)
            apply_status(conn, self.channel, state, lambda active: post_status(self.token, self.channel, active))
        if not self.initialized:
            print("UKRAINEALARM ready: official community, district and region checked", flush=True)
        self.initialized = True
        self.version = version
        self.checked = time.monotonic()


async def run_official_alerts(key, db_url, channel, token):
    monitor = OfficialMonitor(key, db_url, channel, token)
    failures = 0
    while True:
        delay = POLL_SECONDS
        try:
            await asyncio.to_thread(monitor.poll)
            failures = 0
        except Exception as exc:
            failures += 1
            code = getattr(exc, "code", None)
            reason = f"HTTP {code}" if code else type(exc).__name__
            if isinstance(exc, ValueError) and str(exc).startswith("catalog lookup failed for "):
                reason = str(exc)
            print(f"UKRAINEALARM check failed: {reason}", flush=True)
            delay = min(300, POLL_SECONDS * failures)
            if code == 429:
                after = exc.headers.get("Retry-After", "")
                if after.isdecimal():
                    delay = max(delay, int(after))
            if failures == 1:
                await asyncio.to_thread(notify_admin,
                    "⚠️ UkraineAlarm: перевірка або публікація не підтверджена. Перевірте Railway.")
        await asyncio.sleep(delay)
