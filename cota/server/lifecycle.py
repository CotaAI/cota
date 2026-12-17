"""Bind Web transport, workbench and Application to one Sanic lifetime."""
import asyncio
import logging
import os
import sys
from urllib.parse import urlsplit

from sanic import response

logger = logging.getLogger(__name__)


def _mount_debug_on_sanic(app, viewer):
    """Reverse-proxy debug viewer routes through the main Sanic port."""
    import httpx
    prefix = '/debug/' + viewer.token

    @app.get(prefix + '/<path:path>')
    @app.get(prefix + '/')
    async def debug_proxy(request, path=''):
        upstream = f'{viewer.origin}/{viewer.token}/{path}'
        if request.query_string:
            upstream += '?' + request.query_string
        upstream_host = urlsplit(viewer.origin).netloc
        async with httpx.AsyncClient() as client:
            resp = await client.get(upstream, headers={'Host': upstream_host})
        return response.raw(
            resp.content,
            status=resp.status_code,
            content_type=resp.headers.get('content-type', 'text/html'),
        )


async def _close_debug(app):
    viewer, app.ctx.debug_viewer = app.ctx.debug_viewer, None
    if viewer is not None:
        try:
            await viewer.close()
        except Exception as error:
            logger.warning('Cannot close Cota workbench (%s)', type(error).__name__)


async def _start_debug(app, agent):
    from cota.debug.inspector import Inspector
    from cota.debug.server import WorkbenchServer
    viewer = app.ctx.debug_viewer = WorkbenchServer(Inspector(agent))
    embed = agent.store.debug_enabled and os.environ.get('COTA_DEBUG_EMBED', '').lower() in ('1', 'true', 'yes')
    try:
        url = await viewer.start()
        if embed:
            _mount_debug_on_sanic(app, viewer)
            url = f'/debug/{viewer.token}/'
        sys.stderr.write(f'Cota 工作台：{url}\n')
        sys.stderr.flush()
    except Exception as error:
        logger.warning('Cota workbench unavailable (%s); Bot service continues', type(error).__name__)
        await _close_debug(app)


def register_lifecycle(app, *, workbench):
    application = app.ctx.application
    agent = app.ctx.agent
    service = app.ctx.web_service

    async def configure(manager):
        if service is not None:
            manager.get_channel('web').get_transport().bind(service)

    @app.listener('before_server_start')
    async def start(app, loop):
        try:
            await application.start(configure=configure)
            if workbench or agent.store.debug_enabled:
                await _start_debug(app, agent)
        except BaseException:
            await stop(app, loop)
            raise

    async def teardown():
        try:
            await application.close()
        finally:
            try:
                if service is not None:
                    await service.close()
            finally:
                await _close_debug(app)

    @app.listener('before_server_stop')
    async def stop(app, loop):
        if app.ctx.shutdown_task is None:
            app.ctx.shutdown_task = asyncio.create_task(teardown())
            # Observe detached failures if the server's listener waiter is cancelled.
            app.ctx.shutdown_task.add_done_callback(
                lambda task: None if task.cancelled() else task.exception())
        await asyncio.shield(app.ctx.shutdown_task)
