from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message
from dotenv import load_dotenv

from event_engine import EventEngine
from gsi_server import GsiServerConfig, create_app

JSONDict = Dict[str, Any]
CHAT_IDS_PATH = Path(__file__).with_name("chat_ids.json")


def load_chat_ids() -> set[int]:
    if not CHAT_IDS_PATH.exists():
        return set()
    try:
        data = json.loads(CHAT_IDS_PATH.read_text(encoding="utf-8"))
        return {int(x) for x in data}
    except Exception as e:
        print(f"CHAT_IDS_LOAD_FAIL: {e}")
        return set()


def save_chat_ids(ids: set[int]) -> None:
    try:
        CHAT_IDS_PATH.write_text(json.dumps(sorted(ids)), encoding="utf-8")
    except Exception as e:
        print(f"CHAT_IDS_SAVE_FAIL: {e}")


async def main():
    # Надёжно грузим .env рядом с main.py (на Windows это спасает от "не найден .env")
    load_dotenv(dotenv_path=Path(__file__).with_name(".env"))

    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_ids = load_chat_ids()

    gsi_host = os.getenv("GSI_HOST", "127.0.0.1")
    gsi_port = int(os.getenv("GSI_PORT", "3002"))
    gsi_auth_token = os.getenv("GSI_AUTH_TOKEN")

    multikill_window = int(os.getenv("MULTIKILL_WINDOW", "18"))
    debug = os.getenv("DEBUG", "0") == "1"
    debug_payload = os.getenv("DEBUG_PAYLOAD", "0") == "1"

    # Watchdog настройки (можно не задавать в .env — есть дефолты)
    watchdog_interval = float(os.getenv("WATCHDOG_INTERVAL", "5"))
    stale_after_seconds = float(os.getenv("STALE_AFTER_SECONDS", "20"))
    min_duration_for_auto_end = float(os.getenv("MIN_DURATION_FOR_AUTO_END", "5"))

    bot = Bot(token=bot_token)
    dp = Dispatcher()
    engine = EventEngine(
        multikill_window=multikill_window,
        stale_after_seconds=stale_after_seconds,
        min_duration_for_auto_end=min_duration_for_auto_end,
    )

    queue: asyncio.Queue[JSONDict] = asyncio.Queue()

    @dp.message(Command("start"))
    async def on_start(msg: Message):
        if msg.chat.id not in chat_ids:
            chat_ids.add(msg.chat.id)
            save_chat_ids(chat_ids)
        await msg.answer("✅ Бот запущен. Жду события из Dota 2 GSI.")

    async def _safe_send(text: str, *, tag: str) -> None:
        for cid in list(chat_ids):
            try:
                await bot.send_message(cid, text)
            except Exception as e:
                print(f"TG_SEND_FAIL [{tag}] cid={cid}: {e} | text={text!r}")

    async def consume():
        while True:
            payload = await queue.get()
            if debug:
                m = payload.get("map") or {}
                print(f"CONSUME: game_state={m.get('game_state')} matchid={m.get('matchid')} game_time={m.get('game_time')}")
            try:
                instant, endgame = engine.process(payload)
            except Exception as e:
                print(f"ENGINE_ERROR: {e}")
                continue

            if debug and (instant or endgame):
                print(f"ENGINE_MSGS: instant={len(instant)} endgame={len(endgame)}")

            for text in instant:
                await _safe_send(text, tag="instant")

            for text in endgame:
                await _safe_send(text, tag="endgame")

    async def watchdog():
        """
        Если Dota не прислала POST_GAME и просто перестала слать пакеты,
        то через stale_after_seconds матч закроется автоматически.
        """
        while True:
            await asyncio.sleep(watchdog_interval)
            try:
                msgs = engine.tick_watchdog()
            except Exception as e:
                print(f"WATCHDOG_ERROR: {e}")
                continue
            for text in msgs:
                await _safe_send(text, tag="watchdog")

    # Flask -> queue (из другого потока)
    loop = asyncio.get_running_loop()

    def on_payload(payload: JSONDict):
        # кладём в asyncio-очередь из flask-потока
        asyncio.run_coroutine_threadsafe(queue.put(payload), loop)

        # DEBUG лог (можешь потом выключить)
        if debug_payload:
            import json
            print(json.dumps(payload, ensure_ascii=False))
        if debug:
            m = payload.get("map") or {}
            print("GSI:", m.get("game_state"), m.get("matchid"), m.get("game_time"))

    flask_cfg = GsiServerConfig(host=gsi_host, port=gsi_port, auth_token=gsi_auth_token)
    app = create_app(on_payload=on_payload, cfg=flask_cfg)

    def run_flask():
        # use_reloader=False важно, чтобы Flask не стартовал второй процесс/поток “сам”
        app.run(host=flask_cfg.host, port=flask_cfg.port, threaded=True, use_reloader=False)

    t = threading.Thread(target=run_flask, daemon=True)
    t.start()

    # background задачи
    asyncio.create_task(consume())
    asyncio.create_task(watchdog())

    # polling aiogram
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
