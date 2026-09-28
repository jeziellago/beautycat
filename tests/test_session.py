import asyncio

from beautycat.session import DeviceSession


LOG_A = "05-18 23:32:33.884   849   913 I Test: "


class QueueAdb:
    def __init__(self):
        self.lines = asyncio.Queue()

    async def ps(self, serial):
        return {}

    async def clear_logcat(self, serial):
        return None

    async def stream_logcat(self, serial):
        while True:
            line = await self.lines.get()
            if line is None:
                return
            yield line


async def wait_until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), timeout=1)


async def test_clear_discards_pending_old_records_but_keeps_new_records():
    adb = QueueAdb()
    session = DeviceSession(adb, "device")
    events = []
    appended = asyncio.Event()

    async def listener(event):
        events.append(event)
        if event["type"] == "append":
            appended.set()

    session.add_listener(listener)
    await session.start()
    try:
        await adb.lines.put(LOG_A + "old-1")
        await adb.lines.put(LOG_A + "old-2")
        await wait_until(lambda: len(session.snapshot()) == 1)

        await session.clear()
        reset_index = len(events) - 1
        await adb.lines.put(LOG_A + "new-1")
        await adb.lines.put(LOG_A + "new-2")
        await adb.lines.put(None)
        await asyncio.wait_for(appended.wait(), timeout=1)

        post_clear_messages = [
            record["message"]
            for event in events[reset_index + 1:]
            if event["type"] == "append"
            for record in event["records"]
        ]
        assert post_clear_messages == ["new-1", "new-2"]
    finally:
        await session.stop()