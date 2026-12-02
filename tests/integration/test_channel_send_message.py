"""Real Pi calls through a thread-aware channel and the Application outbox."""

import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from cota.application import Application
from cota.channels import InboundMessage, SendCapabilities, SendTarget
from cota.executor.environment import ExecutionEnvironment
from cota.executor.tools import ToolPolicy
from cota.files import FileStorage
from tests.channels.test_plugin_runtime import PartnerChannel
from tests.test_delivery_dispatcher import until
from tests.test_pi_runtime import call


THREAD = 'topic-461'
ROOM = 'room-9274'
SESSION = 'partner:thread-session'
ROUTE = {'thread_id': THREAD, 'parent_chat_id': ROOM}
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aH1sAAAAASUVORK5CYII=')


class ThreadChannel(PartnerChannel):
    async def start(self):
        self.sent = []
        self.described = []
        await super().start()

    def describe_send(self, input_event):
        self.described.append(input_event.event_id)
        route = input_event.metadata['channel_metadata']
        targets = {}
        if route.get('thread_id'):
            targets['main_chat'] = SendTarget('Main group', route['parent_chat_id'], {'location': 'group'})
        return SendCapabilities(attachments=True, mime_types=('image/*',), targets=targets,
                                parameters={'quiet': {'type': 'boolean'}})

    async def send(self, message):
        contents = [self.files.read(message.session_id, ref['id']) for ref in message.attachments]
        self.sent.append((message, contents))


@pytest.fixture
def thread_app(mock_agent, tmp_path):
    mock_agent.files = FileStorage(tmp_path / 'files')
    mock_agent.deploy = 'service'
    mock_agent.environment = ExecutionEnvironment()
    mock_agent.dialogue.update(mode='group', response='passive')
    mock_agent.cleanup = AsyncMock()
    return Application(mock_agent, channel_limits={'delivery_poll_interval': .005},
        channels={'partner': {'enabled': True, 'factory': __name__ + ':ThreadChannel', 'app_id': 'partner-app'}})


async def deliver(app, attachments=()):
    channel = app.runner.get_channel('partner')
    submission = await channel.receive(InboundMessage('', 'alice', THREAD, 'Share the image with the group',
        message_id='incoming', metadata=dict(ROUTE), session_key_override=SESSION,
        attachments=list(attachments), mentioned=True))
    outcome = await submission.wait()
    assert outcome['receipt']['status'] == 'completed'

    async def delivered():
        return await app.store.delivery_summary(SESSION) == 'delivered'
    await until(delivered)
    return channel.sent


def send_schema(request):
    return next(tool['function'] for tool in request['tools'] if tool['function']['name'] == 'send_message')


def workspace(agent):
    agent.deploy = 'personal'
    agent.environment = ExecutionEnvironment('machine', agent.workspace_path)
    return Path(agent.workspace_path)


@pytest.mark.parametrize('source', ['upload', 'workspace'])
async def test_attachment_reaches_main_chat_and_final_reply_returns_to_input_thread(thread_app, mock_agent, source):
    png = mock_agent.files.put(SESSION, 'alice', 'chart.png', PNG)
    pdf = mock_agent.files.put(SESSION, 'alice', 'report.pdf', b'%PDF-report')
    args = {'target': 'main_chat', 'text': 'Chart', 'quiet': True}
    if source == 'workspace':
        (workspace(mock_agent) / 'chart.png').write_bytes(PNG)
        args['paths'] = ['chart.png']
    else:
        args['file_ids'] = [png['id']]
    model = mock_agent._llm_mock.generate_chat
    model.side_effect = [{'tool_calls': [call('send_message', args)]}, {'content': 'Thread reply'}]
    async with thread_app:
        sent = await deliver(thread_app, [png, pdf])
        schema = send_schema(model.call_args_list[0].kwargs)
        props = schema['parameters']['properties']
        expected = {'target', 'file_ids', 'text', 'quiet'}
        if source == 'workspace':
            expected.add('paths')
        assert set(props) == expected
        assert len(thread_app.runner.get_channel('partner').described) == 1
        assert props['target']['enum'] == ['current', 'main_chat']
        assert props['file_ids']['items']['enum'] == [png['id']]
        assert ROOM not in json.dumps(schema) and THREAD not in json.dumps(schema)
        assert len(sent) == 2
        by_chat = {message.chat_id: (message, contents) for message, contents in sent}
        chart, contents = by_chat[ROOM]
        assert (chart.content, [item['name'] for item in chart.attachments], contents) == ('Chart', ['chart.png'], [PNG])
        if source == 'upload':
            assert chart.attachments == [png]
        assert chart.metadata['channel_metadata'] == {'location': 'group'}
        assert chart.metadata['send_options'] == {'quiet': True}
        final, contents = by_chat[THREAD]
        assert (final.content, final.metadata['channel_metadata'], contents) == ('Thread reply', ROUTE, [])
        for message in (chart, final):
            receipt = await thread_app.delivery_status(SESSION, message.event_id)
            assert (receipt['channel'], receipt['scope'], receipt['chat_id']) == (
                'partner', 'partner-app', message.chat_id)


async def test_alternate_destination_can_receive_text_when_files_are_denied(thread_app, mock_agent):
    from cota.llm import LLM
    from tests.test_bot_delegation import local_model, sse, call as native_call, reply

    mock_agent.get_tool_registry().set_policy(ToolPolicy(deny=['send_files']))
    png = mock_agent.files.put(SESSION, 'alice', 'chart.png', PNG)
    requests = []

    async def respond(request):
        body = await request.json()
        requests.append(body)
        if len(requests) == 1:
            props = send_schema(body)['parameters']['properties']
            if 'main_chat' in props['target']['enum']:
                return sse(native_call('send_message', {'target': 'main_chat', 'text': 'Ready'}))
        return sse(reply(''))

    async with local_model(respond) as url, thread_app:
        llm = LLM({'type': 'openai', 'key': 'local-only', 'model': 'test', 'apibase': url})
        mock_agent.llm_instance = lambda name=None: llm
        sent = await deliver(thread_app, [png])
        assert len(requests) == 2
        assert all(set(send_schema(body)['parameters']['properties']) == {'text', 'target', 'quiet'}
                   for body in requests)
        assert [(m.chat_id, m.content, refs) for m, refs in sent] == [(ROOM, 'Ready', [])]


async def test_legacy_file_permission_preserves_current_only_delivery(thread_app, mock_agent):
    (workspace(mock_agent) / 'chart.png').write_bytes(PNG)
    mock_agent.get_tool_registry().set_policy(ToolPolicy(allow=['send_files']))
    model = mock_agent._llm_mock.generate_chat
    model.side_effect = [
        {'tool_calls': [call('send_message', {'paths': ['chart.png'], 'target': 'main_chat'}, 'refused')]},
        {'tool_calls': [call('send_message', {'paths': ['chart.png']}, 'allowed')]},
        {'content': 'Thread reply'},
    ]
    async with thread_app:
        sent = await deliver(thread_app)
        request = model.call_args_list[0].kwargs
        assert set(send_schema(request)['parameters']['properties']) == {'paths', 'text'}
        assert 'send_files' not in [tool['function']['name'] for tool in request['tools']]
        assert [(message.chat_id, contents) for message, contents in sent] == [(THREAD, [PNG]), (THREAD, [])]
        events = await thread_app.store.events(SESSION)
        results = {e['payload']['tool_call_id']: e['payload']['status'] for e in events if e['type'] == 'tool_result'}
        assert results['refused'] in ('blocked', 'error') and results['allowed'] == 'success'


async def test_revoking_target_permission_during_model_call_blocks_prepared_target(thread_app, mock_agent):
    (workspace(mock_agent) / 'chart.png').write_bytes(PNG)
    model = mock_agent._llm_mock.generate_chat

    async def revoke(**kwargs):
        if model.await_count == 1:
            assert 'main_chat' in send_schema(kwargs)['parameters']['properties']['target']['enum']
            mock_agent.get_tool_registry().set_policy(ToolPolicy(allow=['send_files']))
            return {'tool_calls': [call('send_message', {'target': 'main_chat', 'paths': ['chart.png']})]}
        return {'content': 'Thread reply'}

    model.side_effect = revoke
    async with thread_app:
        sent = await deliver(thread_app)
        assert [(message.chat_id, contents) for message, contents in sent] == [(THREAD, [])]
        events = await thread_app.store.events(SESSION)
        result = next(e['payload'] for e in events if e['type'] == 'tool_result')
        assert result['status'] in ('blocked', 'error')


async def test_invalid_channel_declaration_still_allows_a_plain_reply(thread_app, mock_agent):
    async with thread_app:
        channel = thread_app.runner.get_channel('partner')

        def describe(event):
            return SendCapabilities(targets={'main_chat': SendTarget('Main group', '')})

        channel.describe_send = describe
        sent = await deliver(thread_app)
        assert [(m.chat_id, m.content) for m, _ in sent] == [(THREAD, 'hello')]
        request = mock_agent._llm_mock.generate_chat.call_args.kwargs
        assert all(t['function']['name'] != 'send_message' for t in request.get('tools', []))


async def test_image_only_channel_rejects_entire_workspace_batch_before_export(thread_app, mock_agent):
    root = workspace(mock_agent)
    (root / 'chart.png').write_bytes(PNG)
    (root / 'disguised.png').write_bytes(b'%PDF-document')
    mock_agent._llm_mock.generate_chat.side_effect = [
        {'tool_calls': [call('send_message', {'paths': ['chart.png', 'disguised.png'], 'target': 'main_chat'})]},
        {'content': 'Thread reply'},
    ]
    async with thread_app:
        sent = await deliver(thread_app)
        assert [(message.chat_id, contents) for message, contents in sent] == [(THREAD, [])]
        events = await thread_app.store.events(SESSION)
        result = next(e['payload'] for e in events if e['type'] == 'tool_result')
        assert result['status'] == 'error' and 'file_type_unsupported' in str(result['result'])
        assert not list(mock_agent.files.root.glob('f_*'))


async def test_channel_size_limit_filters_uploads_and_rejects_workspace_batch(thread_app, mock_agent):
    root = workspace(mock_agent)
    (root / 'ok.png').write_bytes(PNG)
    (root / 'large.png').write_bytes(PNG + b'x')
    good = mock_agent.files.put(SESSION, 'alice', 'ok.png', PNG)
    large = mock_agent.files.put(SESSION, 'alice', 'large.png', PNG + b'x')
    model = mock_agent._llm_mock.generate_chat
    model.side_effect = [
        {'tool_calls': [call('send_message', {'paths': ['ok.png', 'large.png']})]},
        {'tool_calls': [call('send_message', {'paths': ['missing.png']}, 'missing')]},
        {'content': 'Thread reply'},
    ]
    async with thread_app:
        channel = thread_app.runner.get_channel('partner')
        channel.describe_send = lambda event: SendCapabilities(attachments=True, max_file_bytes=len(PNG))
        sent = await deliver(thread_app, [good, large])
        schema = send_schema(model.call_args_list[0].kwargs)
        assert schema['parameters']['properties']['file_ids']['items']['enum'] == [good['id']]
        assert f'each at most {len(PNG)} bytes' in schema['description']
        assert [(message.content, contents) for message, contents in sent] == [('Thread reply', [])]
        events = await thread_app.store.events(SESSION)
        results = [e['payload'] for e in events if e['type'] == 'tool_result']
        assert [r['status'] for r in results] == ['error', 'error']
        details = [r['result']['details'] for r in results]
        assert [d['reason'] for d in details] == ['file_too_large', 'file_missing']
        assert all(d['max_file_bytes'] == len(PNG) for d in details)
        assert {p.name for p in mock_agent.files.root.glob('f_*')} == {good['id'], large['id']}
