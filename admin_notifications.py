"""Best-effort admin notifications; never interrupt monitoring on notification failure."""
import os
import json
import psycopg
import urllib.parse
import urllib.request


def notify_admin(message):
    token = os.environ.get("BOT_TOKEN", "").strip()
    admin = os.environ.get("ADMIN_ID", "").strip()
    if not token or not admin.isdecimal():
        print("ADMIN NOTICE skipped: BOT_TOKEN or ADMIN_ID missing", flush=True)
        return False
    try:
        payload = urllib.parse.urlencode({"chat_id": admin, "text": message}).encode("utf-8")
        request = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/sendMessage", data=payload
        )
        with urllib.request.urlopen(request, timeout=8) as response:
            if json.load(response).get("ok") is not True:
                print("ADMIN NOTICE rejected by Telegram", flush=True)
                return False
        print("ADMIN NOTICE accepted by Telegram", flush=True)
        return True
    except Exception as exc:
        print(f"ADMIN NOTICE failed: {type(exc).__name__}", flush=True)
        return False

def notify_startup(message):
    """Send startup notice and persist deletion deadline for restart safety."""
    token = os.environ.get("BOT_TOKEN", "").strip()
    admin = os.environ.get("ADMIN_ID", "").strip()
    db_url = os.environ.get("DATABASE_URL", "").strip()
    if not token or not admin.isdecimal() or not db_url:
        print("STARTUP NOTICE skipped: configuration missing", flush=True)
        return False
    try:
        data = urllib.parse.urlencode({"chat_id": admin, "text": message}).encode("utf-8")
        request = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/sendMessage", data=data
        )
        with urllib.request.urlopen(request, timeout=8) as response:
            result = json.load(response)
        if not result.get("ok"):
            return False
        message_id = result["result"]["message_id"]
        with psycopg.connect(db_url, autocommit=True) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS startup_notice_deletions (
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                delete_after TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '5 minutes'),
                PRIMARY KEY(chat_id, message_id)
            )""")
            conn.execute("""INSERT INTO startup_notice_deletions(chat_id, message_id)
                VALUES (%s, %s) ON CONFLICT DO NOTHING""", (int(admin), message_id))
        return True
    except Exception as exc:
        print(f"STARTUP NOTICE failed to send/schedule: {type(exc).__name__}", flush=True)
        return False
