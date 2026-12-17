"""Per-turn tool bindings for Pi discovery, model requests and execution."""
import asyncio
from copy import deepcopy
import json
import logging

from cota.channels.sending import SendCapabilities
from cota.events import BotUtterEvent
from cota.executor.environment import DEFAULT_DEPLOY, ExecutionEnvironment, NATIVE_TOOLS
from cota.executor.tools.registry import PI_EXTENSION_TOOLS
from cota.inputs import is_scheduled_session

logger = logging.getLogger(__name__)

_IMAGE_ENDPOINTS = {
    'image_generate': ('image-generate', 'imageGenerate'),
    'image_understand': ('image-understanding', 'imageUnderstanding'),
}


class TurnTools:
    """Bind one input and intersect its permissions with the live Bot policy."""

    def __init__(self, agent, dst, session_id, *, delegated, app_context):
        self.agent = agent
        self.dst = dst
        self.session_id = session_id
        self._delegated = delegated
        self._scheduled = is_scheduled_session(session_id)
        self.environment = getattr(agent, 'environment', ExecutionEnvironment())
        self.deploy = getattr(agent, 'deploy', DEFAULT_DEPLOY)
        if not isinstance(self.environment, ExecutionEnvironment):
            raise TypeError('Agent environment must be an ExecutionEnvironment')
        self._native_tools = set()
        self._registry = agent.get_tool_registry().for_execution(dst.user_id)
        self.knowledge = getattr(agent, 'knowledge', None)
        self.files = (getattr(agent, 'files', None)
                      if agent.config_path or getattr(agent, '_files', None) is not None else None)
        self._schedule_tool = None
        self._app_context = app_context
        self._context_tool = None
        self._send_capabilities = SendCapabilities()
        self._send_file_ids = ()

    def bind_input(self, initiating_id, group_trigger, *, run_id, group):
        """Only a committed, top-level input can grant these capabilities."""
        if self._delegated:
            return
        if (getattr(self.agent, 'scheduler_enabled', False) and getattr(self.agent, 'scheduler', None) is not None
                and self._registry.is_allowed('schedule')):
            from cota.executor.scheduler.tool import ScheduleTool
            self._schedule_tool = ScheduleTool.from_input(
                self.agent, self.dst, self.session_id, initiating_id, group_trigger)
        if self._app_context is not None:
            self._context_tool = self._app_context.bind(
                self.dst.execution_input, session_id=self.session_id, run_id=run_id,
                scope='scheduled' if self._scheduled else 'group' if group else 'direct')

    def _allowed_tools(self):
        # Policy changes revoke tool access even during an active run.
        registry = self.agent.get_tool_registry()
        live_names = {tool.name for tool in registry.get_allowed_tools()}
        tools = [tool for tool in self._registry.get_allowed_tools() if tool.name in live_names]
        if (self._context_tool is not None and registry.is_allowed('get_app_context')
                and self._registry.is_allowed('get_app_context')):
            tools.append(self._context_tool)
        if (self._schedule_tool is not None and self.agent.scheduler_enabled
                and self._schedule_tool.scheduler is self.agent.scheduler
                and registry.is_allowed('schedule') and self._registry.is_allowed('schedule')):
            tools.append(self._schedule_tool)
        return tools

    def resolve(self, name):
        if name not in ('schedule', 'get_app_context') and self._registry.get(name) is None:
            return None
        return next((tool for tool in self._allowed_tools() if tool.name == name), None)

    def _same_environment(self):
        return (getattr(self.agent, 'deploy', DEFAULT_DEPLOY) == self.deploy
                and getattr(self.agent, 'environment', ExecutionEnvironment()) == self.environment)

    def extension_allowed(self, name):
        if not (self._registry.is_allowed(name) and self.agent.get_tool_registry().is_allowed(name)):
            return False
        if name == 'query_knowledge':
            return self.knowledge is not None
        if name in _IMAGE_ENDPOINTS:
            return self._image_endpoint_config(_IMAGE_ENDPOINTS[name][0]) is not None
        return name == 'web_fetch'

    def authorize_pi(self, name):
        return self._same_environment() and (name in self._native_tools or self.extension_allowed(name))

    def worker_options(self):
        """Private worker configuration. Never include credentials in tool schemas or inventory."""
        options = {'deploy': self.deploy, 'environment': self.environment.to_dict()}
        if self.extension_allowed('query_knowledge'):
            options['knowledge'] = {'guidance': self.knowledge.guidance}
        for name, (endpoint, key) in _IMAGE_ENDPOINTS.items():
            if self.extension_allowed(name):
                options[key] = self._image_endpoint_config(endpoint)
        return options

    def _image_endpoint_config(self, name):
        endpoints = getattr(self.agent, '_image_endpoints', {})
        config = endpoints.get(name)
        if not config or not isinstance(config, dict):
            return None
        for field in ('key', 'apibase', 'model'):
            value = config.get(field)
            if not isinstance(value, str) or not value.strip():
                return None
        result = {'apiKey': config['key'], 'baseUrl': config['apibase'], 'model': config['model'],
                  'type': config.get('type', 'openai'),
                  **{k: config[k] for k in ('size', 'quality', 'response_format') if k in config}}
        if config.get('supports_references') is False:
            result['supportsReferences'] = False
        return result

    def schemas(self, native_tools=(), extension_tools=()):
        names = [item['function']['name'] for item in native_tools]
        if len(set(names)) != len(names) or set(names) != self._native_tools:
            raise ValueError('Pi native tools do not match the bound execution environment')
        names = [item['function']['name'] for item in extension_tools]
        if len(names) != len(set(names)) or set(names) - PI_EXTENSION_TOOLS:
            raise ValueError('Unexpected Pi extension tool definitions')

        tools = [tool.to_openai_schema() for tool in self._allowed_tools()]
        if (send := self.send_schema()) is not None:
            tools.append(send)
        tools.extend(tool for tool in extension_tools if self.extension_allowed(tool['function']['name']))
        tools.extend(native_tools)
        return sorted(tools, key=lambda tool: tool['function']['name'])

    def discover(self, native_inventory, *, has_resources):
        """Validate Pi availability and build the initial diagnostic view."""
        if self.environment.type == 'machine':
            self._native_tools = self.environment.validate_inventory(native_inventory)
        else:
            self._native_tools = set(self.environment.tool_names(has_skills=has_resources))
        rows = []

        def add(name, source, available, reason):
            rows.append({'name': name, 'source': source, 'available': available,
                         **({'reason': reason} if not available else {})})

        unavailable = (native_inventory or {}).get('unavailable', {})
        for name in sorted(NATIVE_TOOLS):
            reason = unavailable.get(name) or (
                'Execution environment: none' if self.environment.type == 'none'
                else 'Not selected by environment.shell')
            add(name, 'pi', name in self._native_tools, reason)
        add('web_fetch', 'cota', self.extension_allowed('web_fetch'), 'Disabled by tools policy')
        for name, (endpoint, _) in _IMAGE_ENDPOINTS.items():
            add(name, 'cota', self.extension_allowed(name), f'Requires {endpoint} endpoint in llms and tool permission')
        add('send_message', 'cota', self.send_schema() is not None,
            'No permitted attachment, channel option or alternative destination for this input')
        add('query_knowledge', 'cota', self.extension_allowed('query_knowledge'),
            'Requires a knowledge source and tool permission')
        allowed = {tool.name for tool in self._allowed_tools()}
        if self._context_tool is not None:
            add('get_app_context', 'cota', 'get_app_context' in allowed, 'Disabled by tools policy')
        add('schedule', 'cota', 'schedule' in allowed,
            'Requires explicit schedule permission, a running scheduler and an identified user request')
        for tool in sorted(self._registry.list_tools(), key=lambda tool: tool.name):
            add(tool.name, 'application', tool.name in allowed,
                'Disabled by tools policy' if tool.enabled else 'Disabled by application')
        return rows

    def bind_send(self, channel_lookup):
        event = self.dst.execution_input
        if event is None or self._delegated:
            return
        name = event.metadata.get('channel')
        if self._scheduled:
            route = (event.metadata.get('schedule') or {}).get('route')
            if not route:
                return
            name = route['channel']
        channel = channel_lookup(name) if channel_lookup else None
        describe = getattr(channel, 'describe_send', None)
        if describe is not None:
            try:
                caps = describe(event)
                if not isinstance(caps, SendCapabilities):
                    raise TypeError('Channel.describe_send must return SendCapabilities')
                self._send_capabilities = deepcopy(caps)
            except Exception:
                logger.exception('Disabling send_message for this turn: channel %s declaration failed', name)
                self._send_capabilities = SendCapabilities()
                return
        elif channel is not None:
            self._send_capabilities = SendCapabilities(attachments=getattr(channel, 'supports_attachments', False) is True)
        else:
            # SDK submissions and bare runtime turns expose files via committed history.
            builtin_files = channel_lookup is None and name in ('cmdline', 'web')
            self._send_capabilities = SendCapabilities(attachments=name in (None, 'application') or builtin_files)
        caps = self._send_capabilities
        self._send_file_ids = tuple(item['id'] for item in event.payload.get('attachments', [])
                                    if caps.accepts_attachment(item))

    def send_schema(self):
        if not self._same_environment():
            return None
        full, files = self._registry.send_permissions()
        live_full, live_files = self.agent.get_tool_registry().send_permissions()
        full = full and live_full
        files = files and live_files and self.files is not None
        return self._send_capabilities.tool_schema(
            paths=files and self.environment.type == 'machine',
            file_ids=self._send_file_ids if full and files else (),
            targets=full and not self._scheduled,
            limits=self.files.capabilities() if files else {})

    async def send_message(self, args, schema, start):
        caps = self._send_capabilities
        try:
            target = caps.validate_call(args, schema)
            paths, file_ids = args.get('paths', []), args.get('file_ids', [])
            references = []
            if paths or file_ids:
                if len(paths) + len(file_ids) > self.files.capabilities()['max_attachments']:
                    raise ValueError('Too many attachments in one message')
                if file_ids:
                    references = await asyncio.to_thread(self.files.references, self.session_id, file_ids)
                    if any(not caps.accepts_attachment(item) for item in references):
                        raise ValueError('This channel cannot send the requested attachment type or size')
                if paths:
                    constraints = {'accepts_mime': caps.accepts_mime} if caps.mime_types else {}
                    if caps.max_file_bytes is not None:
                        constraints['max_file_bytes'] = caps.max_file_bytes
                    references.extend(await asyncio.to_thread(
                        self.files.import_paths, self.session_id, self.dst.user_id,
                        self.environment.workspace, paths, **constraints))
        except (ValueError, OSError) as error:
            details = getattr(error, 'details', {})
            if caps.max_file_bytes is not None and 'max_file_bytes' in details:
                details = {**details, 'max_file_bytes': min(details['max_file_bytes'], caps.max_file_bytes)}
            text = json.dumps({'error': str(error), **details}, ensure_ascii=False) if details else str(error)
            return {'content': [{'type': 'text', 'text': text}], 'details': details, 'isError': True}

        metadata = self.dst.reply_metadata('tool')
        if target != 'current':
            destination = caps.targets[target]
            metadata = {'source': 'tool', 'send_target': {'chat_id': destination.chat_id},
                        'channel_metadata': destination.metadata}
        options = {key: args[key] for key in caps.parameters if key in args}
        if options:
            metadata['send_options'] = options
        self.dst.append_event(BotUtterEvent(args.get('text', ''), attachments=references,
            metadata=metadata, tool_event_id=start.event_id, run_id=start.run_id))
        return {'status': 'committed', 'attachments': references}
