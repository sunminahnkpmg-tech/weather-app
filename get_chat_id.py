"""텔레그램 Chat ID 확인용 도우미.

1. 봇에게 아무 메시지나 보낸다. (예: /start)
2. .env에 TELEGRAM_BOT_TOKEN을 넣고 `python get_chat_id.py` 실행
"""

import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")
token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
if not token or token == "your_bot_token_here":
    sys.exit(".env에 TELEGRAM_BOT_TOKEN을 먼저 설정하세요.")

body = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=10).json()
if not body.get("ok"):
    sys.exit(f"오류: {body.get('description')}")

chats = {}
for upd in body["result"]:
    msg = upd.get("message") or upd.get("channel_post") or {}
    chat = msg.get("chat")
    if chat:
        name = chat.get("title") or chat.get("first_name") or chat.get("username") or ""
        chats[chat["id"]] = f"{name} ({chat['type']})"

if not chats:
    sys.exit("받은 메시지가 없습니다. 봇에게 먼저 메시지를 보낸 뒤 다시 실행하세요.")

for cid, desc in chats.items():
    print(f"TELEGRAM_CHAT_ID={cid}   ← {desc}")
