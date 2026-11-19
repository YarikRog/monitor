import json
import os
from pathlib import Path

from telethon import TelegramClient, events
from telethon.sessions import StringSession

from filter import filter_message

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
        if value and value not in seen:
            result.append(value)
            seen.add(value)
    return result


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

    @client.on(events.NewMessage(chats=sources))
    async def handle_new_message(event):
        message_text = event.raw_text or ""
        result = filter_message(message_text)
        if not result["matched"]:
            return

        chat = await event.get_chat()
        source_name = getattr(chat, "title", None) or getattr(chat, "username", None)
        source_name = source_name or str(event.chat_id)

        print("\n" + "=" * 60)
        print("НАЙДЕНО УПОМИНАНИЕ НАСЕЛЁННОГО ПУНКТА")
        print(f"Населённые пункты: {', '.join(result['places'])}")
        print(f"Источник: {source_name}")
        print(f"ID сообщения: {event.id}")
        print(f"Текст:\n{message_text}")
        print("=" * 60, flush=True)

    print(f"Мониторинг запускается. Источников: {len(sources)}")
    for source in sources:
        print(f" - {source}")
    print("Режим предпросмотра: сообщения только выводятся в лог, рассылки нет.")

    if session_string:
        print("Используется TELEGRAM_SESSION из переменных окружения.")
    else:
        print("Используется локальная файловая сессия.")

    with client:
        client.run_until_disconnected()


if __name__ == "__main__":
    main()
