"""Pi adapter for jobs owned by the sender of one identified input."""
from cota.events import EventType
from cota.events.utils.delegation import is_delegated_session
from cota.executor.tools.base import Tool
from cota.inputs import input_event_id, is_scheduled_session
from .backend import MAX_OWNER_JOBS, MIN_INTERVAL


class ScheduleTool(Tool):
    name = 'schedule'
    description = (
        'Manage this sender’s scheduled Bot tasks in this conversation. Create requires name, text, '
        'and schedule. Use an existing job_id to update, pause, resume, or cancel. List shows jobs, '
        'and history shows recent executions and delivery status, optionally filtered by job_id. '
        f'Each owner can keep up to {MAX_OWNER_JOBS} active or paused jobs.'
    )
    parameters = {
        'type': 'object', 'additionalProperties': False, 'required': ['action'],
        'properties': {
            'action': {'type': 'string', 'enum': ['create', 'list', 'update', 'pause', 'resume', 'cancel', 'history']},
            'job_id': {'type': 'string', 'description': 'The id returned by create or list.'},
            'name': {'type': 'string', 'description': 'Short label for the task.'},
            'text': {'type': 'string', 'description': 'Self-contained instructions for a fresh Bot session.'},
            'notify': {'type': 'boolean', 'description': 'Send the final reply to this chat if supported. Defaults to false.'},
            'schedule': {
                'type': 'object', 'additionalProperties': False, 'required': ['type'],
                'properties': {
                    'type': {'type': 'string', 'enum': ['at', 'every', 'cron']},
                    'at': {'type': 'string', 'description': 'One-shot date/time (ISO 8601) or delay such as +2h.'},
                    'every_seconds': {'type': 'number', 'minimum': MIN_INTERVAL, 'description': 'Fixed interval in seconds.'},
                    'expr': {'type': 'string', 'description': 'Five-field cron expression, e.g. 0 9 * * 1-5.'},
                    'tz': {'type': 'string', 'description': 'IANA time zone, e.g. Asia/Shanghai. Default UTC.'},
                },
            },
        },
    }

    def __init__(self, agent, owner, session_id, route):
        self.scheduler = agent.scheduler
        self.owner = owner
        self.session_id = session_id
        self.route = route

    @classmethod
    def from_input(cls, agent, dst, session_id, event_id, group_trigger):
        """Bind to the recorded initiating event. A group's context can include later speakers."""
        if (not event_id or session_id != dst.session_id or is_delegated_session(session_id)
                or is_scheduled_session(session_id)):
            return None
        event = next((e for e in reversed(dst.events) if e.event_id == event_id), None)
        if event is None or event.type != EventType.USER_UTTER:
            return None
        meta = event.metadata
        owner, channel, chat = meta.get('sender_id'), meta.get('channel'), meta.get('chat_id')
        message = meta.get('message_id')
        if (meta.get('sender') != 'user' or not all(isinstance(s, str) and s.strip() and len(s) <= 255
                                                    for s in (owner, channel, chat, message))
                or event_id != input_event_id(message)):
            return None
        group = agent.dialogue.get('mode', 'direct') == 'group'
        if group != (meta.get('mode') == 'group'):
            return None
        if group and (not group_trigger or group_trigger.get('reason') != 'mention'
                      or group_trigger.get('mode') != 'group' or meta.get('mentioned') is not True):
            return None
        channel_metadata = meta.get('channel_metadata', {})
        if not isinstance(channel_metadata, dict):
            return None
        try:
            route = agent.scheduler.route(channel, chat, channel_metadata)
        except ValueError:
            return None  # Malformed delivery data must not abort an otherwise valid turn.
        return cls(agent, owner, session_id, route)

    async def execute(self, *, action, **fields):
        if fields.keys() - self.parameters['properties'].keys():
            raise ValueError('Unsupported schedule arguments')
        return await self.scheduler.manage(action, owner=self.owner, origin_session=self.session_id,
                                           route=self.route, **fields)
