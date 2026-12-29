import asyncio
import json
from datetime import datetime, timezone
import hashlib
import html
import re
import time
import unicodedata
import os
import urllib.parse
import urllib.request

import psycopg
from pathlib import Path

from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession

from filter import filter_message
from threat_classifier import classify_alert, WINDOW_SECONDS
from admin_notifications import notify_admin
from monitor_notices import MAX_POST_AGE_SECONDS, MonitorNotices, source_label
from official_alerts import run_official_alerts
from power_status import POWER_SETTING, is_power_source, run_power_status

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SESSION_NAME = str(Path(os.environ.get("TELEGRAM_SESSION_DIR", str(BASE_DIR))) / "obukhiv_monitor_session")


def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as file:
        return json.load(file)


def get_sources(config):
    """Return configured Telegram source usernames/chats, without placeholders."""
    configured = config.get("telegram", {}).get("channel_sources", [])
    env_source = os.environ.get("TARGET_CHANNEL", "").strip()
    env_channels = os.environ.get("TELEGRAM_CHANNELS", "")
    sources = configured if isinstance(configured, list) else []
    sources = [*sources, *(part.strip() for part in env_channels.replace("\n", ",").split(","))]
    if env_source:
        sources.append(env_source)

    result = []
    seen = set()
    for source in sources:
        value = str(source).strip()
        if value and value not in seen and not is_power_source(value):
            result.append(value)
            seen.add(value)
    return result


def duplicate_fingerprint(message_text):
    """Fingerprint near-identical reports, without hiding meaningful updates.

    Only formatting, links and whitespace are ignored. Direction, quantity,
    altitude and all substantive words remain part of the fingerprint.
    """
    text = unicodedata.normalize("NFKC", message_text or "").casefold().replace("ё", "е")
    if not text.strip():
        return None
    # Never silence alert transitions or explicit updates, even if repeated.
    if re.search(r"\b(?:тривога|тревога|відбій|отбой|скасування|отмена)\b", text):
        return None
    if re.search(r"\b(?:ще|ещ[её]|додатков\w*|дополнительн\w*|друг\w*|інш\w*|"
                 r"нов\w*|змін\w*|измен\w*|розверн\w*|разверн\w*|"
                 r"два|дві|три|чотири|несколько|декілька)\b", text):
        return None
    text = re.sub(r"https?://\S+|t\.me/\S+", " ", text)
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()



def bare_place_repeat_key(message_text, places):
    """Only deduplicate place-only pings; preserve all substantive updates."""
    if len(places) != 1:
        return None
    text = unicodedata.normalize("NFKC", message_text or "").casefold()
    place = unicodedata.normalize("NFKC", places[0]).casefold()
    # Strip punctuation, symbols and emoji, but not additional words.
    words = re.findall(r"[^\\W_]+", text, flags=re.UNICODE)
    place_words = re.findall(r"[^\\W_]+", place, flags=re.UNICODE)
    if words == place_words:
        return place
    return None


def find_published_parent(conn, event, chat_id):
    """Return the channel message ID of the replied-to post, if we published it."""
    reply = event.reply_to
    if not reply or not reply.reply_to_msg_id:
        return None
    peer = getattr(reply, "reply_to_peer_id", None)
    source_id = utils.get_peer_id(peer) if peer is not None else event.chat_id
    parent = conn.execute("""SELECT published_message_id FROM delivered_alerts
        WHERE source_id=%s AND message_id=%s AND chat_id=%s
          AND published_message_id IS NOT NULL
          AND reply_saved_at > NOW() - INTERVAL '30 days'""",
        (source_id, reply.reply_to_msg_id, chat_id)).fetchone()
    return parent[0] if parent else None


def add_reply_parameters(conn, payload, event):
    parent_id = find_published_parent(conn, event, payload["chat_id"])
    if parent_id:
        payload["reply_parameters"] = json.dumps({
            "message_id": parent_id,
            "allow_sending_without_reply": True,
        })


def prune_reply_links(conn):
    return conn.execute("""UPDATE delivered_alerts
        SET published_message_id=NULL, reply_saved_at=NULL
        WHERE reply_saved_at <= NOW() - INTERVAL '30 days'""").rowcount


def send_channel_message(request):
    with urllib.request.urlopen(request, timeout=20) as response:
        result = json.load(response)
    return result["result"]["message_id"]


def main():
    config = load_config()
    api_id = os.environ.get("TELEGRAM_API_ID", "").strip()
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()

    if not api_id or not api_hash:
        raise SystemExit(
            "Не заданы TELEGRAM_API_ID и TELEGRAM_API_HASH. "
            "Добавь их в переменные окружения Railway; не записывай секреты в Git."
        )

    try:
        api_id = int(api_id)
    except ValueError as exc:
        raise SystemExit("TELEGRAM_API_ID должен быть числом.") from exc

    sources = get_sources(config)
    if not sources:
        raise SystemExit(
            "Источники пока не настроены. Добавь TELEGRAM_CHANNELS "
            "в Railway Variables (username через запятую)."
        )

    session_string = os.environ.get("TELEGRAM_SESSION", "").strip()
    session = StringSession(session_string) if session_string else SESSION_NAME
    client = TelegramClient(session, api_id, api_hash)

    db_url = os.environ.get("DATABASE_URL", "").strip()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not db_url or not token:
        raise SystemExit("Collector needs DATABASE_URL and BOT_TOKEN")

    last_admin_notice = {}

    def report_error(category, message):
        now = time.monotonic()
        previous = last_admin_notice.get(category)
        if previous is None or now - previous >= 600:
            last_admin_notice[category] = now
            notify_admin(message)

    # Resolve channel username to numeric chat ID once. Dedup tables use BIGINT.
    channel_target = None
    channel_setting = os.environ.get("ALERT_CHANNEL", "").strip()
    if channel_setting:
        try:
            if not (channel_setting.startswith("@") or channel_setting.lstrip("-").isdigit()):
                raise ValueError("ALERT_CHANNEL must be @username or numeric chat ID")
            request = urllib.request.Request(
                "https://api.telegram.org/bot" + token + "/getChat",
                data=urllib.parse.urlencode({"chat_id": channel_setting}).encode("utf-8"),
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                channel_info = json.load(response)
            if not channel_info.get("ok") or channel_info["result"].get("type") != "channel":
                raise ValueError("ALERT_CHANNEL is not an accessible Telegram channel")
            channel_target = int(channel_info["result"]["id"])
            print(f"CHANNEL TARGET OK: {channel_target}", flush=True)
        except urllib.error.URLError as exc:
            # A transient network failure must not disable a configured numeric channel.
            if channel_setting.lstrip("-").isdigit():
                channel_target = int(channel_setting)
                print(f"CHANNEL TARGET NETWORK ERROR: {type(exc).__name__}; using numeric ID {channel_target}", flush=True)
            else:
                print(f"CHANNEL TARGET NETWORK ERROR: {type(exc).__name__}; username unresolved", flush=True)
                print("❌ 📢 Тимчасово не вдалося визначити канал через мережеву помилку.")
        except Exception as exc:
            print(f"CHANNEL TARGET ERROR: {type(exc).__name__}; channel disabled", flush=True)
            print("❌ 📢 Канал не підключено: перевірте ALERT_CHANNEL та права бота.")


    if not channel_target:
        report_error("channel", "❌ Монітор: канал публікацій недоступний. Перевірте ALERT_CHANNEL і логи Railway.")

    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS service_health (
            service TEXT PRIMARY KEY, last_ok TIMESTAMPTZ NOT NULL)""")
        conn.execute("DELETE FROM service_health WHERE service='collector_caught_up'")

    if channel_target:
        with psycopg.connect(db_url, autocommit=True) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS delivered_alerts (
                source_id BIGINT NOT NULL, message_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                PRIMARY KEY(source_id, message_id, chat_id))""")
            conn.execute("ALTER TABLE delivered_alerts ADD COLUMN IF NOT EXISTS published_message_id BIGINT")
            conn.execute("ALTER TABLE delivered_alerts ADD COLUMN IF NOT EXISTS reply_saved_at TIMESTAMPTZ")
            conn.execute("""UPDATE delivered_alerts SET reply_saved_at=NOW()
                WHERE published_message_id IS NOT NULL AND reply_saved_at IS NULL""")

    def clean_reply_links():
        if not channel_target:
            return
        try:
            with psycopg.connect(db_url, autocommit=True, connect_timeout=5) as conn:
                count = prune_reply_links(conn)
            print(f"REPLY RETENTION OK: cleared={count}", flush=True)
        except psycopg.Error as exc:
            print(f"REPLY RETENTION ERROR: {type(exc).__name__}", flush=True)

    clean_reply_links()


    # Diagnostic storage only: failures must never block alert delivery.
    def record_filter_decision(source_id, message_id, decision, places=(), detail=None, message_text=None):
        try:
            with psycopg.connect(db_url, autocommit=True, connect_timeout=5) as log_conn:
                log_conn.execute("""INSERT INTO filter_decisions
                    (source_id, message_id, decision, places, detail, message_text)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (source_id, message_id, decision) DO UPDATE
                    SET message_text = COALESCE(filter_decisions.message_text, EXCLUDED.message_text)""",
                    (source_id, message_id, decision, list(places), detail,
                     (message_text or "")[:10000]))
        except Exception as exc:
            print(f"FILTER LOG ERROR: {type(exc).__name__}", flush=True)

    def prune_filter_journal():
        try:
            with psycopg.connect(db_url, autocommit=True, connect_timeout=5) as log_conn:
                log_conn.execute(
                    "DELETE FROM filter_decisions WHERE created_at < NOW() - INTERVAL '7 days'")
            print("FILTER JOURNAL RETENTION OK: 7 days", flush=True)
        except Exception as exc:
            print(f"FILTER JOURNAL RETENTION ERROR: {type(exc).__name__}", flush=True)

    try:
        with psycopg.connect(db_url, autocommit=True, connect_timeout=10) as log_conn:
            log_conn.execute("""CREATE TABLE IF NOT EXISTS filter_decisions (
                source_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                decision TEXT NOT NULL,
                places TEXT[] NOT NULL DEFAULT '{}',
                detail TEXT,
                message_text TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY(source_id, message_id, decision)
            )""")
            log_conn.execute("ALTER TABLE filter_decisions ADD COLUMN IF NOT EXISTS message_text TEXT")
        print("FILTER JOURNAL OK", flush=True)
        prune_filter_journal()
    except Exception as exc:
        print(f"FILTER JOURNAL INIT ERROR: {type(exc).__name__}", flush=True)

    # Serialize live events and polling to prevent PostgreSQL transaction contention.
    delivery_lock = asyncio.Lock()
    notices = MonitorNotices(notify_admin)
    source_names = {}

    async def process_new_message(event):
        message_text = event.raw_text or ""
        # Safety: historical recovery is for diagnostics, never a delayed air-threat broadcast.
        # Apply to BOTH live events and polling so a reconnect cannot spam subscribers.
        message_date = getattr(event, "date", None)
        notice_key = (event.chat_id, event.id)
        if message_date is not None:
            age_seconds = (datetime.now(timezone.utc) - message_date).total_seconds()
            if age_seconds >= MAX_POST_AGE_SECONDS:
                notices.expired(notice_key, age_seconds)
                record_filter_decision(event.chat_id, event.id, "skipped_stale",
                                       detail=f"age_seconds={int(age_seconds)}",
                                       message_text=message_text)
                print(f"STALE SKIP: source={event.chat_id}, id={event.id}, age={int(age_seconds)}s", flush=True)
                return
        chat = await event.get_chat()
        if is_power_source(getattr(chat, "username", None)):
            return
        result = filter_message(message_text)
        # Replies are forwarded only when they name a listed place.
        # A database error propagates, so polling retries the post later.
        parent_id = None
        if channel_target and event.reply_to:
            with psycopg.connect(db_url, autocommit=True, connect_timeout=5) as conn:
                parent_id = find_published_parent(conn, event, channel_target)
        is_followup = parent_id is not None
        if not result["matched"]:
            record_filter_decision(event.chat_id, event.id, "no_place_match", message_text=message_text)
            print(f"New message received: chat={event.chat_id}, id={event.id}; filter=no match", flush=True)
            return

        record_filter_decision(event.chat_id, event.id, "matched", result["places"],
                               "geographic" if result["matched"] else "reply_followup", message_text=message_text)

        source_name = getattr(chat, "title", None) or getattr(chat, "username", None)
        source_name = source_name or str(event.chat_id)
        username = getattr(chat, "username", None)
        private_label = source_names.get(event.chat_id) or source_label(
            f"@{username}" if username else source_name)

        print("\n" + "=" * 60)
        print("НАЙДЕНО УПОМИНАНИЕ НАСЕЛЁННОГО ПУНКТА")
        print(f"Населённые пункты: {', '.join(result['places'])}")
        print(f"Источник: {source_name}")
        print(f"ID сообщения: {event.id}")
        print(f"Текст:\n{message_text}")
        print("=" * 60, flush=True)

        # Public channel posts have a stable t.me link; private sources may not.
        source_username = getattr(chat, "username", None)
        source_link = (
            f"https://t.me/{source_username}/{event.id}"
            if source_username else None
        )
        # Compact message; Python \n creates real line breaks in Telegram.
        place_title = ", ".join(result["places"]) if result["places"] else "Повідомлення"
        clean_text = message_text.replace("\r\n", "\n").replace("\r", "\n").strip()
        source_label = html.escape(source_name)
        if source_link:
            source_label = '<a href="' + html.escape(source_link, quote=True) + '">' + source_label + '</a>'
        alert = (
            ("" if is_followup and not result["places"]
             else "🚨 <b>" + html.escape(place_title) + "</b>\n\n")
            + html.escape(clean_text[:3200])
            + "\n\n📢 " + source_label
        )
        # Unknown or changed situations are always delivered.
        # Every reply to a published post is forwarded: no text dedup, no cooldown.
        content_hash = None if is_followup else duplicate_fingerprint(message_text)
        alert_type = classify_alert(message_text)
        cooldown_key = (
            result["places"][0] + "|" + alert_type
            if not is_followup and alert_type == "place_ping" and len(result["places"]) == 1
            else None
        )
        if not channel_target:
            return
        chat_id = channel_target
        try:
            with psycopg.connect(db_url, autocommit=True) as conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS recent_alert_content (
                    chat_id BIGINT NOT NULL, content_hash TEXT NOT NULL,
                    source_id BIGINT NOT NULL, first_seen DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY(chat_id, content_hash))""")
                conn.execute("""CREATE TABLE IF NOT EXISTS delivered_alerts (
                    source_id BIGINT NOT NULL, message_id BIGINT NOT NULL,
                    chat_id BIGINT NOT NULL,
                    PRIMARY KEY(source_id, message_id, chat_id))""")
                conn.execute("""CREATE TABLE IF NOT EXISTS recent_place_pings (
                    chat_id BIGINT NOT NULL, place_key TEXT NOT NULL,
                    first_seen DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY(chat_id, place_key))""")
                with conn.transaction():
                    claimed = conn.execute("""INSERT INTO delivered_alerts
                        (source_id, message_id, chat_id) VALUES (%s,%s,%s)
                        ON CONFLICT DO NOTHING RETURNING chat_id""",
                        (event.chat_id, event.id, chat_id)).fetchone()
                    if not claimed:
                        record_filter_decision(event.chat_id, event.id, "already_processed", result["places"], message_text=message_text)
                        return
                    if cooldown_key:
                        now = time.time()
                        row = conn.execute("""INSERT INTO recent_place_pings
                            (chat_id, place_key, first_seen) VALUES (%s, %s, %s)
                            ON CONFLICT (chat_id, place_key) DO UPDATE
                            SET first_seen=EXCLUDED.first_seen
                            WHERE recent_place_pings.first_seen < EXCLUDED.first_seen - %s
                            RETURNING place_key""",
                            (chat_id, cooldown_key, now, WINDOW_SECONDS)).fetchone()
                        if not row:
                            record_filter_decision(event.chat_id, event.id, "suppressed_cooldown", result["places"], message_text=message_text)
                            print(f"THREAT DUPLICATE suppressed: key={cooldown_key}, channel={chat_id}", flush=True)
                            return
                    if content_hash:
                        # Atomic database claim protects against concurrent live/poll handlers.
                        now = time.time()
                        row = conn.execute("""INSERT INTO recent_alert_content
                            (chat_id, content_hash, source_id, first_seen)
                            VALUES (%s, %s, %s, %s)
                            ON CONFLICT (chat_id, content_hash) DO UPDATE
                            SET source_id=EXCLUDED.source_id,
                                first_seen=EXCLUDED.first_seen
                            WHERE recent_alert_content.first_seen < EXCLUDED.first_seen - 90
                            RETURNING source_id""",
                            (chat_id, content_hash, event.chat_id, now)).fetchone()
                        if not row:
                            record_filter_decision(event.chat_id, event.id, "suppressed_same_content", result["places"], message_text=message_text)
                            print(f"CONTENT DUPLICATE suppressed: source={event.chat_id}, id={event.id}, channel={chat_id}", flush=True)
                            return
                    try:
                        payload = {"chat_id": chat_id, "text": alert, "parse_mode": "HTML"}
                        payload["link_preview_options"] = json.dumps({"is_disabled": True})
                        add_reply_parameters(conn, payload, event)
                        data = urllib.parse.urlencode(payload).encode()
                        req = urllib.request.Request(
                            "https://api.telegram.org/bot" + token + "/sendMessage", data=data)
                        try:
                            published_id = await asyncio.to_thread(send_channel_message, req)
                        except Exception as exc:
                            notices.send_failed(notice_key, private_label, exc)
                            raise
                        elapsed = (datetime.now(timezone.utc) - message_date).total_seconds() if message_date else None
                        notices.send_ok(notice_key, elapsed)
                        conn.execute("""UPDATE delivered_alerts SET published_message_id=%s, reply_saved_at=NOW()
                            WHERE source_id=%s AND message_id=%s AND chat_id=%s""",
                            (published_id, event.chat_id, event.id, chat_id))
                        record_filter_decision(event.chat_id, event.id, "channel_sent", result["places"], message_text=message_text)
                        print(f"Alert sent: source={event.chat_id}, id={event.id}, channel={chat_id}", flush=True)
                    except Exception as exc:
                        record_filter_decision(event.chat_id, event.id, "channel_send_failed", result["places"], type(exc).__name__, message_text=message_text)
                        print(f"Alert delivery failed: source={event.chat_id}, id={event.id}, error={type(exc).__name__}", flush=True)
                        raise
        except psycopg.Error as exc:
            print("Database error: " + type(exc).__name__, flush=True)
            await asyncio.to_thread(report_error, "database",
                f"❌ Монітор: помилка бази даних ({type(exc).__name__}). Перевірте Railway.")

    @client.on(events.NewMessage(chats=sources))
    async def handle_new_message(event):
        try:
            async with delivery_lock:
                await process_new_message(event)
        except Exception as exc:
            code = getattr(exc, "code", None)
            reason = f"HTTP {code}" if code else type(exc).__name__
            if not notices.pending((event.chat_id, event.id)):
                await asyncio.to_thread(report_error, "telegram",
                    f"❌ Монітор: помилка обробки допису ({reason}). Перевірте Railway.")
            raise

    print(f"Мониторинг запускается. Источников: {len(sources)}")
    for source in sources:
        print(f" - {source}")
    print("Режим рассылки: только ALERT_CHANNEL.")

    if session_string:
        print("Используется TELEGRAM_SESSION из переменных окружения.")
    else:
        print("Используется локальная файловая сессия.")

    with client:
        async def check_sources():
            for source in sources:
                try:
                    entity = await client.get_entity(source)
                    messages = await client.get_messages(entity, limit=1)
                    notices.source_ok(source, "read")
                    if messages:
                        sample = filter_message(messages[0].raw_text or "")
                        print(f"Source OK: {source}; latest_id={messages[0].id}; filter_match={sample['matched']}; places={sample['places']}", flush=True)
                    else:
                        print(f"Source OK: {source}; no visible messages", flush=True)
                except Exception as exc:
                    print(f"Source ERROR: {source}; {type(exc).__name__}: {exc}", flush=True)
                    notices.source_failed(source, "read", exc)

        async def audit_recent_messages():
            for source in sources:
                try:
                    entity = await client.get_entity(source)
                    checked = 0
                    matches = []
                    async for msg in client.iter_messages(entity, limit=100):
                        checked += 1
                        result = filter_message(msg.raw_text or "")
                        if result["matched"]:
                            matches.append((msg.id, result["places"]))
                    print(f"AUDIT {source}: checked={checked}, matched={len(matches)}", flush=True)
                    for message_id, places in matches[:10]:
                        print(f"AUDIT MATCH {source}: id={message_id}, places={places}", flush=True)
                    if len(matches) > 10:
                        print(f"AUDIT {source}: {len(matches)-10} additional matches omitted", flush=True)
                except Exception as exc:
                    print(f"AUDIT ERROR {source}: {type(exc).__name__}: {exc}", flush=True)

        async def poll_missed_messages():
            """Recover posts missed by live updates, with durable per-channel cursors."""
            with psycopg.connect(db_url, autocommit=True) as conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS channel_cursors (
                    source_id BIGINT PRIMARY KEY, last_id BIGINT NOT NULL)""")

            channels = []
            for source in sources:
                stage = "read"
                try:
                    entity = await client.get_entity(source)
                    source_id = int(entity.id)
                    label = source_label(f"@{entity.username}" if getattr(entity, "username", None) else source)
                    source_names[utils.get_peer_id(entity)] = label
                    stage = "database"
                    with psycopg.connect(db_url, autocommit=True) as conn:
                        row = conn.execute(
                            "SELECT last_id FROM channel_cursors WHERE source_id=%s",
                            (source_id,)
                        ).fetchone()
                        if row is None:
                            stage = "read"
                            latest = await client.get_messages(entity, limit=1)
                            notices.source_ok(source, "read")
                            stage = "database"
                            baseline = latest[0].id if latest else 0
                            conn.execute(
                                """INSERT INTO channel_cursors(source_id, last_id)
                                   VALUES (%s, %s) ON CONFLICT DO NOTHING""",
                                (source_id, baseline)
                            )
                            print(f"POLL BASELINE: {source} id={baseline} (old posts not replayed)", flush=True)
                    channels.append((source, entity, source_id))
                except Exception as exc:
                    print(f"POLL SETUP ERROR: {source}: {type(exc).__name__}: {exc}", flush=True)
                    notices.source_failed(source, stage, exc)

            # Heartbeat is written only after a full polling pass.
            # Subscriber service checks its freshness without contacting Telegram.
            # The service-health table is initialized before starting either task.
            last_journal_prune = time.monotonic()
            while True:
                if time.monotonic() - last_journal_prune >= 86400:
                    prune_filter_journal()
                    clean_reply_links()
                    last_journal_prune = time.monotonic()
                successful_sources = 0
                has_backlog = False
                for source, entity, source_id in channels:
                    stage = "database"
                    try:
                        with psycopg.connect(db_url, autocommit=True) as conn:
                            row = conn.execute(
                                "SELECT last_id FROM channel_cursors WHERE source_id=%s",
                                (source_id,)
                            ).fetchone()
                            if row is None:
                                notices.source_failed(source, stage, LookupError())
                                continue
                            cursor = row[0]
                        notices.source_ok(source, "database")
                        # Oldest first; do not skip messages when more than 100 arrive.
                        stage = "read"
                        messages = await asyncio.wait_for(
                            client.get_messages(entity, limit=100, min_id=cursor, reverse=True),
                            timeout=30
                        )
                        notices.source_ok(source, "read")
                        for msg in messages:
                            if msg.id <= cursor:
                                continue
                            print(f"POLL RECOVER: {source} id={msg.id}", flush=True)
                            stage = "process"
                            await handle_new_message(msg)
                            stage = "database"
                            with psycopg.connect(db_url, autocommit=True) as conn:
                                conn.execute(
                                    "UPDATE channel_cursors SET last_id=%s WHERE source_id=%s",
                                    (msg.id, source_id)
                                )
                            cursor = msg.id
                        successful_sources += 1
                        if len(messages) == 100:
                            has_backlog = True
                            print(f"POLL BACKLOG: {source} batch=100", flush=True)
                    except Exception as exc:
                        print(f"POLL ERROR: {source}: {type(exc).__name__}: {exc}", flush=True)
                        if stage in {"read", "database"}:
                            notices.source_failed(source, stage, exc)
                complete_pass = bool(channels) and successful_sources == len(sources)
                try:
                    with psycopg.connect(db_url, autocommit=True) as conn:
                        if complete_pass and not has_backlog:
                            conn.execute("""INSERT INTO service_health(service, last_ok)
                                VALUES ('collector_caught_up', NOW())
                                ON CONFLICT(service) DO UPDATE SET last_ok=EXCLUDED.last_ok""")
                        else:
                            conn.execute("DELETE FROM service_health WHERE service='collector_caught_up'")
                except psycopg.Error as exc:
                    print(f"FOLLOW-UP HEARTBEAT ERROR: {type(exc).__name__}", flush=True)
                if successful_sources != len(sources):
                    print(f"POLL PARTIAL: checked={successful_sources}/{len(sources)}; heartbeat not updated", flush=True)
                # Do not mark a failed/partial pass healthy.
                if channels and successful_sources == len(channels) and len(channels) == len(sources):
                    try:
                        with psycopg.connect(db_url, autocommit=True) as conn:
                            conn.execute("""INSERT INTO service_health(service, last_ok)
                                VALUES ('collector', NOW())
                                ON CONFLICT(service) DO UPDATE SET last_ok=EXCLUDED.last_ok""")
                    except psycopg.Error as exc:
                        print(f"HEARTBEAT ERROR: {type(exc).__name__}", flush=True)
                await asyncio.sleep(5)

        alarm_key = os.environ.get("UKRAINE_ALARM_API_KEY", "").strip()
        if alarm_key and channel_target:
            official_task = client.loop.create_task(
                run_official_alerts(alarm_key, db_url, channel_target, token)
            )
        elif alarm_key:
            print("UkraineAlarm: для офіційних повідомлень потрібен доступний ALERT_CHANNEL.")

        notice_task = client.loop.create_task(notices.run())
        power_task = None
        power_setting = os.environ.get(POWER_SETTING, "").strip()
        if power_setting and channel_target and is_power_source(power_setting):
            def publish_power(text):
                payload = {
                    "chat_id": channel_target,
                    "text": text,
                    "parse_mode": "HTML",
                    "link_preview_options": json.dumps({"is_disabled": True}),
                }
                request = urllib.request.Request(
                    "https://api.telegram.org/bot" + token + "/sendMessage",
                    data=urllib.parse.urlencode(payload).encode("utf-8"),
                )
                return send_channel_message(request)

            power_task = client.loop.create_task(run_power_status(
                client, psycopg.connect, db_url, publish_power, notices))
        elif power_setting:
            print("POWER SOURCE DISABLED: invalid source or no publication channel", flush=True)
        client.loop.run_until_complete(check_sources())
        client.loop.create_task(poll_missed_messages())
        client.loop.create_task(asyncio.to_thread(notify_admin,
            "✅ Колектор «Обухів | Монітор» запустився на Railway."))
        if os.environ.get("RUN_STARTUP_AUDIT", "").strip() == "1":
            client.loop.run_until_complete(audit_recent_messages())
        try:
            client.run_until_disconnected()
        finally:
            tasks = [notice_task]
            if power_task is not None:
                tasks.append(power_task)
            if alarm_key and channel_target:
                tasks.append(official_task)
            for task in tasks:
                task.cancel()
            client.loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))


if __name__ == "__main__":
    import error_alerts
    error_alerts.install()
    main()
