"""Opt-in public electricity status relay; independent of air-alert processing."""
import asyncio
from datetime import datetime, timezone
from html import escape
import re

from telethon.errors import FloodWaitError

POWER_USERNAME = "svitlobot_obukhiv"
POWER_HANDLE = "@" + POWER_USERNAME
POWER_SETTING = "POWER_STATUS_CHANNEL"
POLL_SECONDS = 25
# A late power status is still useful: its first line carries the event time.
MAX_POWER_AGE_SECONDS = 6 * 60 * 60
_HEADER = re.compile(
    r"(?:[🔴🟢]\ufe0f?\s*)?(?:[01]\d|2[0-3]):[0-5]\d\s+"
    r"Світло\s+(?:зникло|з['’ʼ‘`]?явилос[яь])\s*[.!]?",
    re.IGNORECASE,
)


def is_power_source(value):
    name = str(value or "").strip().casefold().rstrip("/")
    return name in {POWER_USERNAME, POWER_HANDLE, "https://t.me/" + POWER_USERNAME,
                    "http://t.me/" + POWER_USERNAME, "t.me/" + POWER_USERNAME}


def status_text(raw_text, message_id, posted_at, now=None):
    if not isinstance(message_id, int) or message_id <= 0:
        return None
    if posted_at is None or posted_at.tzinfo is None:
        return None
    age = ((now or datetime.now(timezone.utc)) - posted_at).total_seconds()
    if not -60 <= age < MAX_POWER_AGE_SECONDS:
        return None
    body = (raw_text or "").strip()
    if not body or not _HEADER.fullmatch(body.splitlines()[0].strip()):
        return None
    return (f'💡 Обухів · СвітлоБот • група 5.2\n\n{escape(body[:3200], quote=False)}\n\n'
            f'📢 <a href="https://t.me/{POWER_USERNAME}/{message_id}">СвітлоБот ⚡️ Обухів</a>')


class PowerCursor:
    """Claim each source post once, even across restarts and overlapping workers."""
    def __init__(self, connect, db_url, source_id):
        self.connect = connect
        self.db_url = db_url
        self.source_id = source_id

    def current(self, baseline=None):
        with self.connect(self.db_url, autocommit=True, connect_timeout=5) as conn:
            if baseline is not None:
                conn.execute("""CREATE TABLE IF NOT EXISTS power_status_cursor (
                    source_id BIGINT PRIMARY KEY, last_id BIGINT NOT NULL)""")
                conn.execute("""INSERT INTO power_status_cursor(source_id, last_id)
                    VALUES (%s,%s) ON CONFLICT DO NOTHING""", (self.source_id, baseline))
            return int(conn.execute("""SELECT last_id FROM power_status_cursor
                WHERE source_id=%s""", (self.source_id,)).fetchone()[0])

    def claim(self, message_id):
        with self.connect(self.db_url, autocommit=True, connect_timeout=5) as conn:
            return conn.execute("""UPDATE power_status_cursor SET last_id=%s
                WHERE source_id=%s AND last_id < %s RETURNING last_id""",
                (message_id, self.source_id, message_id)).fetchone() is not None


async def relay_batch(messages, cursor, send, notices):
    for msg in sorted(messages, key=lambda msg: msg.id):
        text = status_text(msg.raw_text, msg.id, msg.date)
        if not text:
            await asyncio.to_thread(cursor.claim, msg.id)
            continue
        try:
            await asyncio.to_thread(send, text)
        except Exception as exc:
            # The cursor stays put, so the next poll sends this post again.
            # A rare duplicate is better than a missed power status.
            notices.send_failed((POWER_HANDLE, msg.id), POWER_HANDLE, exc)
            print(f"POWER STATUS SEND ERROR: id={msg.id} {type(exc).__name__}", flush=True)
            break
        else:
            print(f"POWER STATUS SENT: id={msg.id}", flush=True)
            await asyncio.to_thread(cursor.claim, msg.id)


async def run_power_status(client, connect, db_url, send, notices):
    entity = cursor = None
    while True:
        stage = "read"
        delay = POLL_SECONDS
        try:
            if entity is None:
                candidate = await asyncio.wait_for(client.get_entity(POWER_HANDLE), timeout=15)
                if not is_power_source(getattr(candidate, "username", None)):
                    raise LookupError("Electricity source did not resolve to the configured channel")
                latest = await asyncio.wait_for(client.get_messages(candidate, limit=1), timeout=15)
                notices.source_ok(POWER_HANDLE, "read")
                stage = "database"
                candidate_cursor = PowerCursor(connect, db_url, int(candidate.id))
                last = await asyncio.to_thread(candidate_cursor.current, latest[0].id if latest else 0)
                notices.source_ok(POWER_HANDLE, "database")
                entity, cursor = candidate, candidate_cursor
                print(f"POWER SOURCE READY: {POWER_HANDLE}", flush=True)
            else:
                stage = "database"
                last = await asyncio.to_thread(cursor.current)
                notices.source_ok(POWER_HANDLE, "database")
            stage = "read"
            messages = await asyncio.wait_for(client.get_messages(
                entity, limit=40, min_id=last, reverse=True), timeout=15)
            notices.source_ok(POWER_HANDLE, "read")
            stage = "database"
            await relay_batch(messages, cursor, send, notices)
        except FloodWaitError as exc:
            delay = max(delay, exc.seconds + 1)
            notices.source_failed(POWER_HANDLE, stage, exc)
            print(f"POWER SOURCE FLOOD WAIT: {delay}s", flush=True)
        except Exception as exc:
            delay = max(delay, 60)
            notices.source_failed(POWER_HANDLE, stage, exc)
            print(f"POWER SOURCE ERROR: {stage} {type(exc).__name__}", flush=True)
        await asyncio.sleep(delay)
