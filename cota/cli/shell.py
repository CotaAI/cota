"""Interactive terminal lifetime, session-scoped recovery and reminders."""
from functools import cached_property
import logging
import os
import sys

from cota.agent import Agent
from cota.application import Application

from .common import configure_execution_logging, install_bot_dependencies

logger = logging.getLogger(__name__)


async def _start_scheduler(config_path: str, *, message_bus):
    """Schedule shell inputs through its serial queue, preserving conversation identity."""
    from cota.executor.scheduler import SchedulerService, set_scheduler_service
    from cota.channels.events import InboundMessage

    service = SchedulerService(store_path=os.path.join(config_path, 'scheduler_jobs.json'),
                               config_path=config_path)

    async def on_job_fire(job):
        text = job.payload.get('text', f'[Reminder] {job.name}')
        await message_bus.publish_inbound(InboundMessage(
            channel='cmdline', sender_id=job.user_id or 'scheduler',
            chat_id=job.session_id or 'default', session_key_override=job.session_id or None,
            content=f'[定时提醒] {text}', metadata={'source': 'scheduler', 'job_name': job.name}))

    service.set_callback(on_job_fire)
    set_scheduler_service(service)
    await service.start()
    return service


async def _start_shell_debug(agent, session_id=None, live_tracker=None):
    from cota.debug.inspector import Inspector
    from cota.debug.server import WorkbenchServer, session_url

    viewer = WorkbenchServer(Inspector(agent, live_tracker=live_tracker))
    try:
        url = await viewer.start()
        sys.stderr.write(f'Cota 工作台：{session_url(url, session_id)}\n')
        sys.stderr.flush()
    except Exception as error:
        logger.warning('Cota 工作台未启动（%s），Shell 继续运行', type(error).__name__)
        await viewer.close()
        return None
    return viewer


class ShellApplication(Application):
    """Scope recovery and live debug output to the current terminal."""

    def __init__(self, agent, *, channels, debug, workbench):
        super().__init__(agent, channels=channels)
        self.debug = debug
        self.workbench = workbench
        self.latest_processor = None

    @cached_property
    def terminal(self):
        return self.prepare_channels().channels['cmdline']

    async def _recover_unstarted(self):
        # Opening a terminal must not execute pending Web or platform work.
        await super()._recover_unstarted(session_id=self.terminal.session_key)

    def _processor(self, inbound, *args, **kwargs):
        processor = super()._processor(inbound, *args, **kwargs)
        if self.workbench and inbound.session_key == self.terminal.session_key:
            self.latest_processor = processor
        return processor

    async def _execute(self, inbound, *args, **kwargs):
        try:
            return await super()._execute(inbound, *args, **kwargs)
        finally:
            if self.debug and inbound.session_key == self.terminal.session_key:
                self.terminal.flush_output()


async def shell(args):
    """Start single-agent interactive shell."""
    config_path = args.config
    install_bot_dependencies(config_path)

    agent = Agent.load_from_path(path=config_path)
    if (getattr(agent, 'dialogue', None) or {}).get('mode', 'direct') != 'direct':
        await agent.cleanup()
        raise ValueError('cota shell requires dialogue.mode=direct; use Application or a group Channel for group mode')
    configure_execution_logging(agent, args)
    is_debug = getattr(args, "debug", False)
    show_workbench = is_debug or getattr(args, 'workbench', False)
    scheduled = getattr(agent, 'scheduler_enabled', False)
    channels = {'cmdline': {'enabled': True, 'personal_session': scheduled}}
    app = ShellApplication(agent, channels=channels, debug=is_debug, workbench=show_workbench)
    viewer = reminders = None
    try:
        terminal = app.terminal
        if show_workbench:
            viewer = await _start_shell_debug(agent, terminal.session_key,
                                             lambda: getattr(app.latest_processor, 'dst', None))
        await app.start()
        if scheduled:
            sys.stderr.write('终端不支持定时任务主动通知，可在本会话中查询执行记录。\n')
        else:
            reminders = await _start_scheduler(config_path, message_bus=app.runner.message_bus)
        sys.stderr.write("Cmdline channel started. Type /stop to exit.\n")
        sys.stderr.flush()
        try:
            await terminal.wait_closed()
        finally:
            if reminders:
                await reminders.stop()
    finally:
        try:
            await app.close()
        finally:
            if viewer:
                await viewer.close()
