"""Disposable browser delivery; VIDEO source artifacts are never acknowledged."""
import asyncio
import logging
from aiohttp import web
from . import encrypted_store

HEADERS = {"Cache-Control": "no-store, private", "X-Content-Type-Options": "nosniff"}


async def view(request):
    try:
        store = encrypted_store.get_store()
        name = request.query.get("file", "")
        _, entry = store.check(name)
        if entry[2] is None:
            raise ValueError("Not a browser delivery")
        data, mime = store.read(name)
        return web.Response(body=data, content_type=mime, headers=HEADERS)
    except (ValueError, OSError) as error:
        raise web.HTTPNotFound(text=str(error), headers=HEADERS) from error


async def acknowledge(request):
    try:
        encrypted_store.get_store().delete(request.query.get("file", ""), output_only=True)
    except (ValueError, OSError) as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    return web.json_response({"deleted": True}, headers=HEADERS)


async def cleanup_context(app):
    async def cleanup():
        while True:
            await asyncio.sleep(60)
            try:
                if encrypted_store._store is not None:
                    encrypted_store._store.expire()
            except OSError:
                logging.getLogger(__name__).exception("Encrypted video cleanup failed")
    task = asyncio.create_task(cleanup())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    if encrypted_store._store is not None:
        encrypted_store._store.close()


try:
    from server import PromptServer
except ImportError:
    pass
else:
    PromptServer.instance.routes.get("/external_ffmpeg/encrypted/view")(view)
    PromptServer.instance.routes.post("/external_ffmpeg/encrypted/ack")(acknowledge)
    PromptServer.instance.app.cleanup_ctx.append(cleanup_context)
