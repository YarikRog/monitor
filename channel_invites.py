"""Admin-authored invitations from the subscriber bot to its public channel."""
import json
import os
import urllib.error

CHANNEL_BUTTON = {"text": "Перейти в канал", "url": "https://t.me/obukhiv_monitor"}


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS channel_invites (
        id BIGINT PRIMARY KEY, admin_id BIGINT NOT NULL, body TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'draft', resume_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS channel_invite_recipients (
        invite_id BIGINT NOT NULL REFERENCES channel_invites(id), chat_id BIGINT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY (invite_id, chat_id)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS channel_invite_pending
        ON channel_invite_recipients(invite_id, chat_id) WHERE state='pending'""")


def preview(conn, api, admin_id, update_id, body):
    if not body:
        api("sendMessage", {"chat_id": admin_id, "text":
            "Введіть /broadcast і текст запрошення в одному повідомленні. "
            "Перевірте текст і натисніть кнопку розсилки."})
        return
    conn.execute("""INSERT INTO channel_invites (id, admin_id, body)
        VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING""", (update_id, admin_id, body))
    buttons = [[CHANNEL_BUTTON], [
        {"text": "Надіслати підписникам", "callback_data": f"invite:send:{update_id}"},
        {"text": "Скасувати", "callback_data": f"invite:cancel:{update_id}"}
    ]]
    api("sendMessage", {"chat_id": admin_id, "text": body,
                        "reply_markup": json.dumps({"inline_keyboard": buttons})})


def confirm(conn, api, callback):
    chat = (callback.get("message") or {}).get("chat") or {}
    admin = os.environ.get("ADMIN_ID", "").strip()
    user = (callback.get("from") or {}).get("id")
    parts = (callback.get("data") or "").split(":")
    authorized = admin.isdecimal() and str(user) == admin and chat.get("id") == user
    if not (authorized and chat.get("type") == "private" and len(parts) == 3
            and parts[0] == "invite" and parts[1] in ("send", "cancel")
            and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 10):
        answer = "Ця дія недоступна."
    else:
        invite_id = int(parts[2])
        state = "sending" if parts[1] == "send" else "cancelled"
        with conn.transaction():
            changed = conn.execute("""UPDATE channel_invites SET state=%s
                WHERE id=%s AND admin_id=%s AND state='draft' RETURNING id""",
                (state, invite_id, user)).fetchone()
            if not changed:
                answer = "Цю чернетку вже опрацьовано."
            elif state == "cancelled":
                answer = "Розсилку скасовано."
            else:
                count = conn.execute("""INSERT INTO channel_invite_recipients (invite_id, chat_id)
                    SELECT %s, chat_id FROM subscribers WHERE active AND chat_id > 0""",
                    (invite_id,)).rowcount
                answer = f"Розсилку підтверджено. Отримувачів: {count}."
    # The database decision survives an expired Telegram callback.
    try:
        api("answerCallbackQuery", {"callback_query_id": callback["id"], "text": answer,
                                    "show_alert": True})
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Invite confirmation receipt: {type(exc).__name__}", flush=True)


def retry_delay(error):
    try:
        with error:
            seconds = int(json.load(error)["parameters"]["retry_after"])
        return max(1, seconds)
    except (KeyError, TypeError, ValueError, OSError):
        return 60


def deliver_batch(conn, api):
    campaign = conn.execute("""SELECT id, admin_id, body FROM channel_invites
        WHERE state='sending' AND resume_at <= NOW() ORDER BY id LIMIT 1""").fetchone()
    if not campaign:
        return False
    invite_id, admin_id, body = campaign
    markup = json.dumps({"inline_keyboard": [[CHANNEL_BUTTON]]})
    for _ in range(8):
        # Commit the claim before sending. After a lost response or a restart an
        # uncertain attempt stays visible and is not sent to the same reader again.
        row = conn.execute("""UPDATE channel_invite_recipients SET state='uncertain'
            WHERE invite_id=%s AND chat_id=(SELECT chat_id FROM channel_invite_recipients
                WHERE invite_id=%s AND state='pending' ORDER BY chat_id LIMIT 1)
            AND state='pending' RETURNING chat_id""", (invite_id, invite_id)).fetchone()
        if not row:
            break
        chat_id = row[0]
        try:
            api("sendMessage", {"chat_id": chat_id, "text": body, "reply_markup": markup})
            result = "sent"
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                delay = retry_delay(exc)
                with conn.transaction():
                    conn.execute("""UPDATE channel_invites
                        SET resume_at=NOW() + %s * INTERVAL '1 second' WHERE id=%s""",
                        (delay, invite_id))
                    conn.execute("""UPDATE channel_invite_recipients SET state='pending'
                        WHERE invite_id=%s AND chat_id=%s""", (invite_id, chat_id))
                return False
            result = "failed" if 400 <= exc.code < 500 else "uncertain"
        except (OSError, ValueError, RuntimeError):
            result = "uncertain"
        conn.execute("""UPDATE channel_invite_recipients SET state=%s
            WHERE invite_id=%s AND chat_id=%s""", (result, invite_id, chat_id))
    else:
        return True

    with conn.transaction():
        done = conn.execute("""UPDATE channel_invites SET state='done' WHERE id=%s
            AND state='sending' RETURNING id""", (invite_id,)).fetchone()
        if not done:
            return False
        counts = dict(conn.execute("""SELECT state, COUNT(*) FROM channel_invite_recipients
            WHERE invite_id=%s GROUP BY state""", (invite_id,)).fetchall())
    try:
        api("sendMessage", {"chat_id": admin_id, "text":
            f"Розсилку завершено. Надіслано: {counts.get('sent', 0)}. "
            f"Відхилено: {counts.get('failed', 0)}. Без підтвердження: {counts.get('uncertain', 0)}."})
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Invite summary: {type(exc).__name__}", flush=True)
    return False
