"""Best-effort admin notifications; never interrupt monitoring on notification failure."""
import os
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
            response.read()
        return True
    except Exception as exc:
        print(f"ADMIN NOTICE failed: {type(exc).__name__}", flush=True)
        return False
