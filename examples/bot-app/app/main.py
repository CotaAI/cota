"""Minimal application with live process-local state and no device dependencies."""
from time import monotonic

from cota import Application
from cota.app import ContextRequest


async def setup(app: Application):
    started = monotonic()

    async def status(ctx: ContextRequest):
        return {'uptime_seconds': int(monotonic() - started)}

    app.context.register('status', status, description='获取本次应用启动以来的运行秒数')
