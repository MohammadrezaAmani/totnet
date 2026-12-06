"""Serialize screen updates within each running Telegram bot process."""
import asyncio
from contextlib import asynccontextmanager
from weakref import WeakKeyDictionary, WeakValueDictionary

_loops = WeakKeyDictionary()


@asynccontextmanager
async def screen_lock(brand_id, chat_id):
    loop = asyncio.get_running_loop()
    locks = _loops.setdefault(loop, WeakValueDictionary())
    key = (brand_id, chat_id)
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    async with lock:
        yield
