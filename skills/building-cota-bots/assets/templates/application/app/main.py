"""Replace the local clock with the application's own read-only service."""
from time import monotonic

from cota import Application
from cota.app import ContextRequest


async def setup(app: Application):
    started = monotonic()

    async def status(ctx: ContextRequest):
        return {'uptime_seconds': int(monotonic() - started)}

    app.context.register('status', status, description='查询本次应用启动以来的运行秒数')
