import asyncio
import base64
import gzip
import os
import sys
from pathlib import Path

from pymax import Client

phone = sys.argv[1] if len(sys.argv) > 1 else input("Телефон в формате +7...: ").strip()
workdir = Path(os.environ.get("MAX_SESSION_DIR", "max_session"))
workdir.mkdir(mode=0o700, exist_ok=True)
client = Client(phone=phone, work_dir=str(workdir), session_name="main.db")


async def main() -> None:
    ready = asyncio.Event()

    @client.on_start()
    async def on_start(client: Client) -> None:
        print("\nГрупповые чаты:")
        for c in await client.fetch_chats():
            if c.type != "DIALOG":
                print(f"  chat_id={c.id}  участников={c.participants_count}  {c.title}")
        ready.set()

    task = asyncio.create_task(client.start())
    waiter = asyncio.create_task(ready.wait())
    await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    await client.close()
    task.cancel()
    if not ready.is_set():
        raise SystemExit("Вход не удался, смотрите сообщения выше.")
    encoded = base64.b64encode(gzip.compress((workdir / "main.db").read_bytes(), 9)).decode()
    print("\nsession_b64 (секрет, вставить в настройки дополнения):\n")
    print(encoded)


asyncio.run(main())
