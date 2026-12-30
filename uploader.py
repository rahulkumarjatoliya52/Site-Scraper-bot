import asyncio, logging, os

from telethon import errors, functions, helpers, types
from telethon.network import MTProtoSender
from telethon.tl.alltlobjects import LAYER

log = logging.getLogger("uploader")
PART = 512 * 1024
CONNS = int(os.getenv("UPLOAD_CONNS") or 4)
MAX_TOTAL = int(os.getenv("MAX_TOTAL_CONNS") or 8)
opened = 0


async def connect(client):
    session = client.session
    sender = MTProtoSender(session.auth_key, loggers=client._log, auto_reconnect=False)
    try:
        await asyncio.wait_for(sender.connect(client._connection(
            session.server_address, session.port, session.dc_id,
            loggers=client._log, proxy=client._proxy)), 15)
        hello = functions.InvokeWithLayerRequest(LAYER, functions.InitConnectionRequest(
            api_id=client.api_id, device_model="MediaBot", system_version="Linux",
            app_version="1.0", system_lang_code="en", lang_pack="", lang_code="en",
            query=functions.help.GetConfigRequest()))
        await asyncio.wait_for(sender.send(hello), 15)
        return sender
    except BaseException:
        await sender.disconnect()
        raise


async def fast_upload(client, path, job):
    global opened
    size = path.stat().st_size
    if size <= 10 * 1024 * 1024:
        return await client.upload_file(str(path))

    total = (size + PART - 1) // PART
    file_id = helpers.generate_random_long()
    wanted = max(0, min(CONNS, MAX_TOTAL - opened))
    opened += wanted
    senders = []
    try:
        results = await asyncio.gather(*(connect(client) for _ in range(wanted)),
                                       return_exceptions=True)
        senders = [r for r in results if isinstance(r, MTProtoSender)]
        links = list(senders) or [None]
        parts = iter(range(total))

        with path.open("rb") as handle:
            async def worker(slot):
                for index in parts:
                    handle.seek(index * PART)       # no await between seek and read
                    request = functions.upload.SaveBigFilePartRequest(
                        file_id, index, total, handle.read(PART))
                    for attempt in range(1, 6):
                        job.check()
                        sender = links[slot]
                        try:
                            call = sender.send(request) if sender else client(request)
                            if await asyncio.wait_for(call, 60):
                                break
                        except errors.FloodWaitError as e:
                            if e.seconds > 120:
                                raise RuntimeError("Too many requests (429)")
                            await asyncio.sleep(e.seconds + 1)
                        except Exception as e:
                            log.warning("Part retry %d: %r", attempt, e)
                            links[slot] = None      # use the main connection
                            await asyncio.sleep(attempt)
                    else:
                        raise RuntimeError("Upload connection failed")

            count = len(senders) * 2 or 4
            tasks = [asyncio.create_task(worker(i % len(links))) for i in range(count)]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        return types.InputFileBig(file_id, total, path.name)
    finally:
        opened -= wanted
        await asyncio.gather(*(s.disconnect() for s in senders), return_exceptions=True)
