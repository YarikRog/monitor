"""Publish civil air-alert status from UkraineAlarm to the configured public channel."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import urllib.error
import urllib.parse
import urllib.request

import psycopg

from admin_notifications import notify_admin

API = "https://api.ukrainealarm.com/api/v3/"
POLL_SECONDS = 65
FOLLOWUP_DELAY_SECONDS = 600
FOLLOWUP_WINDOW_SECONDS = 180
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


def followup_text(level):
    icon = {"yellow": "🟡", "red": "🔴"}[level]
    return (f"{icon} Повітряна тривога триває. За останні 10 хвилин у джерелах Обухівського монітора "
            "не було нових повідомлень про Обухівську громаду та околиці. "
            "Дочекайтеся офіційного відбою.")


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
    post_alert_message(token, channel, message)


def post_alert_message(token, channel, message):
    keyboard = {"inline_keyboard": [[{"text": "Мапа тривог", "url": "https://map.ukrainealarm.com/"}]]}
    data = urllib.parse.urlencode({"chat_id": channel, "text": message,
                                  "disable_web_page_preview": "true", "reply_markup": json.dumps(keyboard)}).encode()
    result = request_json(urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data))
    if result.get("ok") is not True:
        raise ValueError("unexpected Telegram response")


def recovery_text(active, level):
    if active:
        icon = {"red": "🔴", "yellow": "🟡"}.get(level, "⚠️")
        level_text = {"red": " (червоний рівень)", "yellow": " (жовтий рівень)"}.get(level, "")
        return (f"{icon} Зв’язок з UkraineAlarm відновлено. "
                f"Офіційний статус: повітряна тривога в Обухівській громаді триває{level_text}. "
                "Дочекайтеся офіційного відбою.")
    return ("✅ Зв’язок з UkraineAlarm відновлено. "
            "За офіційними даними, повітряна тривога в Обухівській громаді наразі не діє.")


def publish_recovery_once(conn, channel, active, level, publish, previous_delivery):
    # An ambiguous recovery send must not be repeated on every poll.
    conn.execute("UPDATE official_air_state SET delivery='recovery_uncertain' WHERE channel_id=%s", (channel,))
    try:
        publish(recovery_text(active, level))
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500:
            conn.execute("UPDATE official_air_state SET delivery=%s WHERE channel_id=%s",
                         (previous_delivery, channel))
        raise
    conn.execute("UPDATE official_air_state SET delivery='sent' WHERE channel_id=%s", (channel,))
    print("UKRAINEALARM recovery status accepted by Telegram", flush=True)
    return "recovered"


def apply_status(conn, channel, active, publish, level=None, observed_at=None,
                 recovery=False, publish_recovery=None):
    row = conn.execute("SELECT active, delivery, alert_level, started_at, duration_seconds FROM official_air_state WHERE channel_id=%s",
                       (channel,)).fetchone()
    if row is None and not active:
        conn.execute("INSERT INTO official_air_state (channel_id, active, delivery) VALUES (%s, FALSE, 'baseline')", (channel,))
        if recovery and publish_recovery:
            return publish_recovery_once(conn, channel, active, level, publish_recovery, "baseline")
        return "unchanged"
    observed_at = observed_at or datetime.now(timezone.utc)
    if row and row[0] == active and row[2] == level and row[1] != "retry":
        if active and row[3] is None:
            conn.execute("UPDATE official_air_state SET started_at=%s WHERE channel_id=%s",
                         (observed_at, channel))
        if row[1] == "recovery_uncertain" and not recovery:
            return "unconfirmed"
        if publish_recovery and (recovery or row[1] == "uncertain"):
            return publish_recovery_once(conn, channel, active, level, publish_recovery, row[1])
        return "unconfirmed" if row[1] == "uncertain" else "unchanged"
    started_at = None
    duration = None
    if active:
        started_at = (row[3] if row and row[0] else None) or observed_at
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
        followup_claimed=CASE
            WHEN official_air_state.active AND EXCLUDED.active
              AND official_air_state.alert_level IN ('red','yellow')
              AND EXCLUDED.alert_level IN ('red','yellow')
              AND official_air_state.alert_level <> EXCLUDED.alert_level THEN FALSE
            WHEN official_air_state.active AND EXCLUDED.active
              THEN official_air_state.followup_claimed ELSE FALSE END,
        level_followup_at=CASE
            WHEN official_air_state.active AND EXCLUDED.active
              AND official_air_state.alert_level IN ('red','yellow')
              AND EXCLUDED.alert_level IN ('red','yellow')
              AND official_air_state.alert_level <> EXCLUDED.alert_level THEN %s
            WHEN official_air_state.active AND EXCLUDED.active
              AND official_air_state.alert_level=EXCLUDED.alert_level
              THEN official_air_state.level_followup_at ELSE NULL END,
        duration_seconds=EXCLUDED.duration_seconds""",
        (channel, active, level, started_at, duration, observed_at + timedelta(seconds=FOLLOWUP_DELAY_SECONDS)))
    try:
        publish(active, level, duration)
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500:
            conn.execute("UPDATE official_air_state SET delivery='retry' WHERE channel_id=%s",
                         (channel,))
        raise
    conn.execute("UPDATE official_air_state SET delivery='sent' WHERE channel_id=%s", (channel,))
    print("UKRAINEALARM official update accepted", flush=True)
    return "sent"


def official_level_text(level):
    color, label = {"red": ("🔴", "Червоний"), "yellow": ("🟡", "Жовтий")}[level]
    return (f"{color} {label} рівень загрози зберігається в Обухівській громаді. "
            "Повітряна тривога триває. Дочекайтеся офіційного відбою.")


def maybe_publish_level_followup(conn, channel, active, level, observed_at, publish):
    """One official-status confirmation per observed yellow/red level change."""
    if not active or level not in {"red", "yellow"}:
        return None
    marker = conn.execute("""SELECT level_followup_at FROM official_air_state
        WHERE channel_id=%s AND active AND alert_level=%s""", (channel, level)).fetchone()
    if not marker or marker[0] is None:
        return None
    row = conn.execute("""UPDATE official_air_state SET followup_claimed=TRUE
        WHERE channel_id=%s AND active AND alert_level=%s AND delivery='sent'
          AND NOT followup_claimed AND level_followup_at<=%s
        RETURNING channel_id""", (channel, level, observed_at)).fetchone()
    if not row:
        return False
    # A just-confirmed recovery message with the same current official status
    # fulfils the reminder rather than producing two adjacent messages.
    if publish is None:
        return True
    try:
        publish(official_level_text(level))
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500 and exc.code != 429:
            print(f"UKRAINEALARM level follow-up rejected: HTTP {exc.code}", flush=True)
        # Do not repeat an ambiguous send or retry in a tight loop.
        # The official transition and polling remain independent.
        raise
    print("UKRAINEALARM level follow-up accepted by Telegram", flush=True)
    return True


def maybe_publish_followup(conn, channel, active, level, observed_at, publish):
    if not active or level not in {"red", "yellow"}:
        return False
    level_result = maybe_publish_level_followup(conn, channel, active, level, observed_at, publish)
    if level_result is not None:
        return level_result
    # Use the same PostgreSQL state and advisory lock as official status delivery.
    # Claim before sending: an ambiguous Telegram result must not produce a duplicate.
    row = conn.execute("""UPDATE official_air_state AS state
        SET followup_claimed=TRUE
        WHERE state.channel_id=%s AND state.active AND state.alert_level=%s
          AND state.delivery='sent' AND NOT state.followup_claimed
          AND %s >= state.started_at + %s * INTERVAL '1 second'
          AND %s < state.started_at + %s * INTERVAL '1 second'
          AND EXISTS (SELECT 1 FROM service_health AS h
                      WHERE h.service='collector_caught_up'
                        AND h.last_ok >= state.started_at + %s * INTERVAL '1 second'
                        AND h.last_ok >= NOW() - INTERVAL '90 seconds')
          AND NOT EXISTS (SELECT 1 FROM delivered_alerts AS d
                          WHERE d.chat_id=state.channel_id AND d.published_message_id IS NOT NULL
                            AND d.reply_saved_at >= state.started_at)
          AND NOT EXISTS (SELECT 1 FROM filter_decisions AS f
                          WHERE f.decision='matched' AND f.created_at >=
                                %s - INTERVAL '10 minutes')
        RETURNING state.channel_id""", (channel, level, observed_at, FOLLOWUP_DELAY_SECONDS,
             observed_at, FOLLOWUP_DELAY_SECONDS + FOLLOWUP_WINDOW_SECONDS,
             FOLLOWUP_DELAY_SECONDS, observed_at)).fetchone()
    if not row:
        return False
    publish(followup_text(level))
    return True


class OfficialMonitor:
    def __init__(self, key, db_url, channel, token):
        self.key, self.db_url, self.channel, self.token = key, db_url, channel, token
        self.scope = None
        self.initialized = False
        self.last_delivery = "unchanged"
        self.recovery_attempted = False

    def fetch(self, path):
        try:
            return get_api(self.key, path)
        except urllib.error.HTTPError as exc:
            print(f"UKRAINEALARM API {path}: HTTP {exc.code}", flush=True)
            raise
        except Exception as exc:
            print(f"UKRAINEALARM API {path} failed: {type(exc).__name__}", flush=True)
            raise

    def poll(self, recovery=False):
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
                    ADD COLUMN IF NOT EXISTS duration_seconds BIGINT,
                    ADD COLUMN IF NOT EXISTS followup_claimed BOOLEAN NOT NULL DEFAULT FALSE,
                    ADD COLUMN IF NOT EXISTS level_followup_at TIMESTAMPTZ""")
            active, level = air_status(self.fetch("alerts"), self.scope)
            self.last_delivery = self.deliver(conn, active, level, datetime.now(timezone.utc),
                                              recovery=recovery)
        if not self.initialized:
            print("UKRAINEALARM ready: official community, district and region checked", flush=True)
        self.initialized = True
        return True

    def deliver(self, conn, active, level, observed_at, recovery=False):
        def publish(active, level, duration):
            post_status(self.token, self.channel, active, level, duration)

        def recovery_publish(text):
            self.recovery_attempted = True
            try:
                post_alert_message(self.token, self.channel, text)
            except urllib.error.HTTPError as exc:
                if 400 <= exc.code < 500:
                    self.recovery_attempted = False
                raise

        try:
            result = apply_status(conn, self.channel, active, publish, level, observed_at,
                                  recovery=recovery, publish_recovery=recovery_publish)
        except Exception as exc:
            print(f"UKRAINEALARM publication stage failed: {type(exc).__name__}", flush=True)
            raise
        if recovery or result in {"recovered", "unconfirmed"}:
            if result == "recovered":
                try:
                    maybe_publish_level_followup(conn, self.channel, active, level, observed_at, None)
                except Exception as exc:
                    print(f"UKRAINEALARM level follow-up accounting failed: {type(exc).__name__}", flush=True)
            return result
        try:
            maybe_publish_followup(conn, self.channel, active, level, observed_at,
                                   lambda text: post_alert_message(self.token, self.channel, text))
        except Exception as exc:
            print(f"UKRAINEALARM follow-up failed: {type(exc).__name__}", flush=True)
        return result


async def run_official_alerts(key, db_url, channel, token):
    monitor = OfficialMonitor(key, db_url, channel, token)
    failures = 0
    reported = False
    while True:
        delay = POLL_SECONDS
        try:
            refreshed = await asyncio.to_thread(monitor.poll,
                                                 recovery=bool(failures) and not monitor.recovery_attempted)
            if refreshed:
                if failures:
                    print("UKRAINEALARM recovered: official status checked", flush=True)
                    if reported:
                        text = ("⚠️ Монітор: офіційний статус UkraineAlarm перевірено, "
                                "але доставку повідомлення в канал не підтверджено."
                                if monitor.last_delivery == "unconfirmed" else
                                "✅ Монітор: перевірку офіційного статусу UkraineAlarm відновлено.")
                        await asyncio.to_thread(notify_admin, text)
                failures = 0
                reported = False
                monitor.recovery_attempted = False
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
