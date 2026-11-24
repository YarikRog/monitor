"""Obukhiv subscriber bot. Requires BOT_TOKEN and DATABASE_URL."""
import csv
import io
import uuid
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

import psycopg

import channel_invites

from filter import filter_message
from admin_notifications import notify_admin, notify_startup

NOTICE = ("Важливо: бот передає повідомлення з неофіційних джерел. "
          "Відсутність повідомлень не означає відсутність небезпеки. "
          "Стежте за офіційними сповіщеннями.")


def api(method, payload):
    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{os.environ['BOT_TOKEN'].strip()}/{method}",
        data=data,
    )
    with urllib.request.urlopen(req, timeout=45) as response:
        result = json.load(response)
    if not result.get("ok"):
        raise RuntimeError(f"Bot API rejected {method}")
    return result["result"]


def initialize(conn):
    with conn.transaction():
        channel_invites.initialize(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                chat_id BIGINT PRIMARY KEY,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value BIGINT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS alert_hearts (
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY(chat_id, message_id, user_id)
            )
        """)
        # One-time migration: restore subscribers who previously used /stop.
        migrated = conn.execute("SELECT 1 FROM bot_state WHERE key = %s", ("stop_removed_v1",)).fetchone()
        if not migrated:
            conn.execute("UPDATE subscribers SET active=TRUE, updated_at=NOW() WHERE active=FALSE")
            conn.execute("INSERT INTO bot_state(key, value) VALUES (%s, 1)", ("stop_removed_v1",))



def send_filter_journal(conn, chat_id):
    # Read-only export, restricted to the configured administrator.
    admin_id = os.environ.get("ADMIN_ID", "").strip()
    if not admin_id.isdecimal() or str(chat_id) != admin_id:
        return
    try:
        rows = conn.execute("""
            SELECT created_at, source_id, message_id, decision, places, detail, message_text
            FROM filter_decisions
            WHERE created_at >= NOW() - INTERVAL '7 days'
            ORDER BY created_at, source_id, message_id, decision
        """).fetchall()
    except psycopg.errors.UndefinedTable:
        api("sendMessage", {"chat_id": chat_id, "text": "Журнал ще не створено."})
        return
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["created_at", "source_id", "message_id", "decision", "places", "detail", "message_text"])
    for created, source, msg, decision, places, detail, body in rows:
        # Protect spreadsheet users against formula injection from source text.
        def safe(value):
            value = str(value or "")
            return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
        writer.writerow([created.isoformat(), source, msg, safe(decision),
                         safe(", ".join(places or [])), safe(detail), safe(body)])
    data = output.getvalue().encode("utf-8-sig")
    if len(data) > 49 * 1024 * 1024:
        api("sendMessage", {"chat_id": chat_id, "text": "Журнал завеликий для Telegram."})
        return
    boundary = uuid.uuid4().hex
    prefix = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"filter_journal.csv\"\r\n"
        "Content-Type: text/csv\r\n\r\n"
    ).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{os.environ['BOT_TOKEN'].strip()}/sendDocument",
        data=prefix + data + f"\r\n--{boundary}--\r\n".encode("ascii"),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        result = json.load(response)
    if not result.get("ok"):
        raise RuntimeError("Bot API rejected journal export")


def process(conn, update):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None or chat.get("type") != "private":
        return
    text = (message.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
    admin_id = os.environ.get("ADMIN_ID", "").strip()
    is_admin = admin_id.isdecimal() and str(chat_id) == admin_id
    if is_admin and command == "/broadcast":
        parts = text.split(maxsplit=1)
        channel_invites.preview(conn, api, chat_id, update["update_id"], parts[1] if len(parts) > 1 else "")
        return
    if is_admin and (text == "📋 Журнал фільтрації" or command == "/journal"):
        send_filter_journal(conn, chat_id)
        return
    if is_admin and command == "/testchannel":
        channel = os.environ.get("ALERT_CHANNEL", "").strip() or "@obukhiv_monitor"
        if not (channel.startswith("@") or channel.lstrip("-").isdigit()):
            api("sendMessage", {"chat_id": chat_id,
                "text": "❌ Невірний ALERT_CHANNEL. Потрібен @username або числовий ID."})
            return
        try:
            api("sendMessage", {
                "chat_id": channel,
                "text": ("🧪 ТЕСТОВЕ ПОВІДОМЛЕННЯ\n\n"
                         "Перевірка публікації повідомлень у каналі «Обухів | Монітор».\n\n"
                         "✅ Це лише технічний тест. Реальної загрози немає."),
            })
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
            print(f"CHANNEL TEST ERROR: {type(exc).__name__}", flush=True)
            api("sendMessage", {"chat_id": chat_id,
                "text": "❌ Тестова публікація не вдалася. Перевір права бота та логи Railway."})
        else:
            api("sendMessage", {"chat_id": chat_id,
                "text": "✅ Тестову публікацію відправлено в " + str(channel)})
        return
    if command == "/start":
        with conn.transaction():
            conn.execute("""
                INSERT INTO subscribers(chat_id, active) VALUES (%s, TRUE)
                ON CONFLICT(chat_id) DO UPDATE SET active=TRUE, updated_at=NOW()
            """, (chat_id,))
        reply = ("👋 Вітаємо в Обухів Монітор!\n\n"
                 "📡 Бот відстежує повідомлення про повітряні загрози в Обухові та навколишніх населених пунктах.\n\n"
                 "🔔 Ви підписані на сповіщення. Важливі повідомлення надходитимуть автоматично.\n\n"
                 "⚠️ Увага! Інформація надходить із неофіційних джерел. Бот не замінює офіційні сигнали повітряної тривоги.\n\n"
                 "🛡️ Бережіть себе та близьких!")
    elif is_admin and (text == "📊 Статистика" or command == "/admin"):
        total, active = conn.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE active) FROM subscribers").fetchone()
        hearts_total, hearts_users, hearts_week = conn.execute("""
            SELECT COUNT(*), COUNT(DISTINCT user_id),
                   COUNT(*) FILTER (WHERE created_at >= NOW() - INTERVAL '7 days')
            FROM alert_hearts
        """).fetchone()
        reply = (f"📊 Статистика бота\n\n"
                 f"👥 Всього користувачів: {total}\n"
                 f"✅ Активні підписки: {active}\n"
                 f"📭 Неактивні підписки: {total - active}\n\n"
                 f"❤️ Всього вподобань: {hearts_total}\n"
                 f"👤 Користувачів з вподобаннями: {hearts_users}\n"
                 f"❤️ За 7 днів: {hearts_week}\n\n"
                 "✉️ Запрошення в канал: /broadcast текст")
    elif command == "/testfilter":
        row = conn.execute("SELECT active FROM subscribers WHERE chat_id=%s", (chat_id,)).fetchone()
        if not row or not row[0]:
            reply = "🔕 Спочатку увімкніть сповіщення командою /start."
        else:
            positive = filter_message("Навчальна перевірка: Обухів та Українка.")
            negative = filter_message("Навчальна перевірка: Львів та Одеса.")
            ok = positive["matched"] and {"Обухів", "Українка"}.issubset(set(positive["places"])) and not negative["matched"]
            reply = (
                "🧪 ПЕРЕВІРКА ФІЛЬТРА (без реальної загрози)\n\n"
                + ("✅" if ok else "❌") + " Пошук населених пунктів: "
                + ("працює" if ok else "потребує перевірки") + "\n"
                + "📍 Знайдено: " + (", ".join(positive["places"]) or "нічого") + "\n"
                + "🚫 Сторонні міста: " + ("відхилено" if not negative["matched"] else "помилковий збіг") + "\n\n"
                + "Це локальний тест фільтра, не перевірка отримання постів із каналів або посилань на них."
            )
    elif command == "/test":
        row = conn.execute("SELECT active FROM subscribers WHERE chat_id=%s", (chat_id,)).fetchone()
        if not row or not row[0]:
            reply = "🔕 Спочатку увімкніть сповіщення командою /start."
        else:
            reply = ("🧪 ТЕСТОВЕ ПОВІДОМЛЕННЯ\n\n"
                     "✅ Бот успішно доставив тестове повідомлення.\n"
                     "⚠️ Це перевірка зв'язку, не повідомлення про небезпеку.")
    else:
        return
    payload = {"chat_id": chat_id, "text": reply}
    if is_admin:
        payload["reply_markup"] = json.dumps({"keyboard": [[{"text": "📊 Статистика"}], [{"text": "📋 Журнал фільтрації"}]], "resize_keyboard": True})
    api("sendMessage", payload)



def process_heart(conn, callback):
    callback_id = callback.get("id")
    if not callback_id:
        return
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    user = callback.get("from") or {}
    chat_id, message_id, user_id = chat.get("id"), message.get("message_id"), user.get("id")
    if callback.get("data") != "heart" or chat.get("type") != "private" or not all(
        isinstance(v, int) for v in (chat_id, message_id, user_id)
    ) or chat_id != user_id:
        api("answerCallbackQuery", {"callback_query_id": callback_id})
        return
    added = conn.execute("""
        INSERT INTO alert_hearts(chat_id, message_id, user_id)
        VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1
    """, (chat_id, message_id, user_id)).fetchone()
    api("answerCallbackQuery", {
        "callback_query_id": callback_id,
        "text": "❤️ Дякуємо!" if added else "❤️ Вже враховано",
    })
    # The source link remains intact; each private chat has one recipient.
    if added:
        markup = message.get("reply_markup") or {}
        rows = markup.get("inline_keyboard") or []
        for row in rows:
            for button in row:
                if button.get("callback_data") == "heart":
                    button["text"] = "❤️ 1"
        try:
            api("editMessageReplyMarkup", {
                "chat_id": chat_id, "message_id": message_id,
                "reply_markup": json.dumps({"inline_keyboard": rows}, ensure_ascii=False),
            })
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
            print(f"HEART MARKUP ERROR: {type(exc).__name__}", flush=True)



def check_collector_health(conn, was_unhealthy):
    """Check collector's database heartbeat; notify only admin on state changes."""
    try:
        row = conn.execute("""
            SELECT EXTRACT(EPOCH FROM (NOW() - last_ok))
            FROM service_health WHERE service='collector'
        """).fetchone()
        unhealthy = not row or row[0] is None or row[0] > 180
    except psycopg.Error as exc:
        # Missing heartbeat table is an unhealthy state, not a process crash.
        print(f"HEALTH CHECK ERROR: {type(exc).__name__}", flush=True)
        unhealthy = True

    if unhealthy and not was_unhealthy:
        notify_admin("❌ 📡 Моніторинг не підтверджує роботу: немає свіжої перевірки джерел понад 3 хвилини. Перевірте Collector у Railway.")
    elif not unhealthy and was_unhealthy:
        notify_admin("✅ 📡 Моніторинг відновив роботу: перевірка джерел знову проходить.")
    return unhealthy



def delete_expired_startup_notices(conn):
    """Delete only recorded startup messages; keep all other admin alerts."""
    try:
        rows = conn.execute("""SELECT chat_id, message_id
            FROM startup_notice_deletions
            WHERE delete_after <= NOW()
            ORDER BY delete_after LIMIT 30""").fetchall()
    except psycopg.errors.UndefinedTable:
        return
    for chat_id, message_id in rows:
        try:
            api("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except urllib.error.HTTPError as exc:
            # Telegram may reject already deleted or too-old messages.
            if exc.code != 400:
                print(f"STARTUP DELETE ERROR: HTTP {exc.code}", flush=True)
                continue
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
            print(f"STARTUP DELETE ERROR: {type(exc).__name__}", flush=True)
            continue
        conn.execute("""DELETE FROM startup_notice_deletions
            WHERE chat_id=%s AND message_id=%s""", (chat_id, message_id))



def main():
    missing = [name for name in ("BOT_TOKEN", "DATABASE_URL") if not os.environ.get(name, "").strip()]
    if missing:
        raise SystemExit("Відсутні або порожні змінні: " + ", ".join(missing))
    if os.environ["DATABASE_URL"].startswith("${{"):
        raise SystemExit("DATABASE_URL не розгорнуто Railway: перевір Reference на Postgres")
    # Only one subscriber instance may long-poll Telegram with this token.
    # Session-level PostgreSQL advisory lock survives transaction commits.
    lock_conn = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
    lock_key = 742091853
    while True:
        acquired = lock_conn.execute(
            "SELECT pg_try_advisory_lock(%s)", (lock_key,)
        ).fetchone()[0]
        if acquired:
            break
        print("SUBSCRIBER STANDBY: another instance owns getUpdates", flush=True)
        time.sleep(10)
    print("SUBSCRIBER POLL LOCK ACQUIRED", flush=True)
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        initialize(conn)
        row = conn.execute("SELECT value FROM bot_state WHERE key='update_offset'").fetchone()
        offset = row[0] if row else None
        print("Бот підписок запущено.", flush=True)
        # Railway can briefly start two instances during deployment.
        # Atomically allow one startup notification per 5 minutes across instances.
        startup_claim = conn.execute("""
            INSERT INTO bot_state(key, value)
            VALUES ('subscriber_startup_notice_at', %s)
            ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value
            WHERE bot_state.value <= EXCLUDED.value - 300
            RETURNING value
        """, (int(time.time()),)).fetchone()
        if startup_claim:
            notify_startup("✅ 🤖 Обухів Монітор: бот підписок запущено на Railway.")
        else:
            print("ADMIN NOTICE startup suppressed: recent notification exists", flush=True)
        last_error_notice = 0.0
        first_poll_error_at = None
        consecutive_poll_errors = 0
        last_health_check = time.monotonic()
        last_notice_cleanup = 0.0
        collector_unhealthy = None
        while True:
            try:
                if time.monotonic() - last_notice_cleanup >= 15:
                    delete_expired_startup_notices(conn)
                    last_notice_cleanup = time.monotonic()
                if time.monotonic() - last_health_check >= 600:
                    collector_unhealthy = check_collector_health(conn, collector_unhealthy)
                    last_health_check = time.monotonic()
                sending_invites = channel_invites.deliver_batch(conn, api)
                updates = api("getUpdates", {
                    "timeout": 0 if sending_invites else 25,
                    **({"offset": offset} if offset is not None else {}),
                    "allowed_updates": json.dumps(["message", "callback_query"]),
                })
                first_poll_error_at = None
                consecutive_poll_errors = 0
                for update in updates:
                    if "callback_query" in update:
                        callback = update["callback_query"]
                        if (callback.get("data") or "").startswith("invite:"):
                            channel_invites.confirm(conn, api, callback)
                        else:
                            process_heart(conn, callback)
                    else:
                        process(conn, update)
                    offset = update["update_id"] + 1
                    with conn.transaction():
                        conn.execute("""
                            INSERT INTO bot_state(key, value) VALUES ('update_offset', %s)
                            ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value
                        """, (offset,))
            except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError, psycopg.Error) as exc:
                print(f"Subscriber bot: {type(exc).__name__}: {exc}", flush=True)
                now = time.monotonic()
                if first_poll_error_at is None:
                    first_poll_error_at = now
                consecutive_poll_errors += 1
                # Ignore transient network resets and short deployment conflicts.
                # Escalate only sustained failures, including persistent HTTP 409.
                if (consecutive_poll_errors >= 3
                        and now - first_poll_error_at >= 60
                        and now - last_error_notice >= 600):
                    notify_admin("❌ 🤖 Бот підписок: повторювана помилка "
                                 + type(exc).__name__ + ". Перевірте Railway.")
                    last_error_notice = now
                time.sleep(5)


if __name__ == "__main__":
    main()
