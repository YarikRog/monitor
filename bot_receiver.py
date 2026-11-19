"""Standalone Bot API smoke test. Run separately from the Telethon collector."""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request


def api(method, payload):
    token = os.environ["BOT_TOKEN"].strip()
    data = urllib.parse.urlencode(payload).encode("utf-8")
    with urllib.request.urlopen(
        urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}", data=data
        ),
        timeout=45,
    ) as response:
        result = json.load(response)
    if not result.get("ok"):
        raise RuntimeError(f"Telegram Bot API rejected {method}")
    return result["result"]


def main():
    if not os.environ.get("BOT_TOKEN", "").strip():
        raise SystemExit("BOT_TOKEN отсутствует в Railway Variables")
    print("Тестовый Bot API запущен; мониторинг каналов не подключён.", flush=True)
    offset = None
    while True:
        try:
            updates = api("getUpdates", {
                "timeout": 25,
                **({"offset": offset} if offset is not None else {}),
                "allowed_updates": json.dumps(["message"]),
            })
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message", {})
                chat_id = message.get("chat", {}).get("id")
                text = message.get("text", "").strip().split(" ", 1)[0].split("@", 1)[0]
                if chat_id is None or message.get("chat", {}).get("type") != "private":
                    continue
                if text == "/start":
                    reply = ("Привіт! Це тестова версія моніторингу Обухова та околиць (30 км).\n\n"
                             "Зараз перевіряємо роботу бота. Сповіщення ще не підключені.\n"
                             "Команда /status покаже стан.")
                elif text == "/status":
                    reply = "Бот працює у тестовому режимі. Моніторингові сповіщення ще не активовані."
                else:
                    continue
                api("sendMessage", {"chat_id": chat_id, "text": reply})
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
            print(f"Bot API: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
