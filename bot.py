import os
import json
from telethon import TelegramClient, events
from filter import filter_message

CONFIG_PATH = "config.json"
if os.path.exists(CONFIG_PATH):
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)
else:
    config = {}

API_ID = int(os.environ.get("TELEGRAM_API_ID", 0))
API_HASH = os.environ.get("TELEGRAM_API_HASH", "")

SESSION_NAME = "obukhiv_bot_session"
TARGET_CHANNEL = os.environ.get("TARGET_CHANNEL", "obukhiv_news_example")

client = TelegramClient(SESSION_NAME, API_ID, API_HASH)

@client.on(events.NewMessage(chats=TARGET_CHANNEL))
async def handle_new_message(event):
    message_text = event.raw_text
    result = filter_message(message_text)
    
    if result["matched"]:
        print("\n" + "="*50)
        print("🎯 НАЙДЕНО СОВПАДЕНИЕ (Режим предпросмотра):")
        print(f"Населенные пункты: {', '.join(result['places'])}")
        print(f"Канал: {TARGET_CHANNEL}")
        print(f"Текст:\n{message_text}")
        print("="*50)

def main():
    if not API_ID or not API_HASH:
        print("⚠️ Внимание: TELEGRAM_API_ID или TELEGRAM_API_HASH не заданы в переменных окружения!")
        return

    print(f"Бот запущен в режиме предпросмотра для канала: {TARGET_CHANNEL}")
    print("Ожидание новых сообщений...")
    client.start()
    client.run_until_disconnected()

if __name__ == "__main__":
    main()
