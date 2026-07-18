import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TARGET_CHANNEL_ID = os.environ["TARGET_CHANNEL_ID"]
ADMIN_ID = int(os.environ["ADMIN_ID"])

# Задержка перед отправкой альбома фото — Telethon присылает каждое фото
# альбома отдельным событием, поэтому нужно немного подождать и собрать их вместе.
ALBUM_COLLECT_DELAY = 2.0
