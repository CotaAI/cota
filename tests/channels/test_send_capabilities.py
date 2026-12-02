import json

import pytest
from jsonschema import Draft7Validator

from cota.channels.cmdline import CmdlineChannel
from cota.channels.web.base import WebChannel
from cota.events import UserUtterEvent


LIMITS = {'max_attachments': 2, 'max_file_bytes': 2048}
FILE_ID = 'f_' + 'a' * 32


@pytest.mark.parametrize('channel_type', [CmdlineChannel, WebChannel])
def test_current_conversation_offers_workspace_files_with_optional_caption(channel_type):
    channel = channel_type({}, None)
    caps = channel.describe_send(UserUtterEvent('Send the report'))
    tool = caps.tool_schema(paths=True, file_ids=(), targets=True, limits=LIMITS)
    assert tool['type'] == 'function'
    assert tool['function']['name'] == 'send_message'
    schema = tool['function']['parameters']
    assert set(schema['properties']) == {'paths', 'text'}
    assert schema['required'] == ['paths']
    assert schema['properties']['paths']['maxItems'] == 2
    assert schema['additionalProperties'] is False
    assert '2048' in tool['function']['description']
    assert caps.validate_call({'paths': ['report.csv']}, tool) == 'current'
    assert caps.validate_call({'paths': ['report.csv'], 'text': 'report'}, tool) == 'current'
    for args in ({}, {'text': 'ordinary reply'}, {'paths': []}, {'paths': ['x'], 'chat_id': 'elsewhere'}):
        with pytest.raises(ValueError):
            caps.validate_call(args, tool)


def test_service_can_offer_only_attachment_ids_from_the_input():
    caps = WebChannel({}, None).describe_send(UserUtterEvent('Return the upload'))
    tool = caps.tool_schema(paths=False, file_ids=(FILE_ID,), targets=False, limits=LIMITS)
    schema = tool['function']['parameters']
    assert set(schema['properties']) == {'text', 'file_ids'}
    assert schema['required'] == ['file_ids']
    assert schema['properties']['file_ids']['items']['enum'] == [FILE_ID]
    assert caps.validate_call({'file_ids': [FILE_ID]}, tool) == 'current'
    for args in ({'paths': ['/tmp/report']}, {'file_ids': ['unknown']}, {'file_ids': [FILE_ID, FILE_ID]}):
        with pytest.raises(ValueError):
            caps.validate_call(args, tool)


def test_image_channel_exposes_only_public_target_choices_and_declared_options():
    from cota.channels.sending import SendCapabilities, SendTarget

    caps = SendCapabilities(attachments=True, mime_types=('image/*',),
        targets={'group': SendTarget('Originating group', 'private-chat-id', {'thread_id': 'private-thread'})},
        parameters={'priority': {'type': 'integer', 'minimum': 1, 'maximum': 3}})
    tool = caps.tool_schema(paths=True, file_ids=(FILE_ID,), targets=True, limits=LIMITS)
    public = json.dumps(tool)
    schema = tool['function']['parameters']
    assert set(schema['properties']) == {'text', 'paths', 'file_ids', 'target', 'priority'}
    assert schema['properties']['target']['enum'] == ['current', 'group']
    assert 'Originating group' in public and 'image/*' in public
    assert 'private-chat-id' not in public and 'private-thread' not in public
    assert caps.accepts_mime('image/webp') and not caps.accepts_mime('application/pdf')
    for args, target in [
        ({'target': 'group', 'text': 'Hi'}, 'group'),
        ({'text': 'Personal note', 'priority': 1}, 'current'),
        ({'target': 'current', 'paths': ['cover.png'], 'file_ids': [FILE_ID]}, 'current'),
    ]:
        assert Draft7Validator(schema).is_valid(args)
        assert caps.validate_call(args, tool) == target
    for args in [
        {'target': 'private-chat-id', 'text': 'hi'}, {'text': 'hi'}, {'target': 'current', 'text': 'hi'},
        {'target': 'group'}, {'target': 'group', 'text': '  '}, {'priority': 1},
        {'text': 'hi', 'priority': 4}, {'paths': ['a', 'b', 'c']},
        {'paths': ['a'], 'file_ids': ['outside']}, {'paths': ['a'], 'metadata': {}},
    ]:
        assert not Draft7Validator(schema).is_valid(args)
        with pytest.raises(ValueError):
            caps.validate_call(args, tool)
    restricted = caps.tool_schema(paths=True, file_ids=(), targets=False, limits=LIMITS)
    assert set(restricted['function']['parameters']['properties']) == {'paths', 'text'}


def test_tool_is_absent_without_an_explicit_send_capability():
    from cota.channels.sending import SendCapabilities, SendTarget

    for caps in (SendCapabilities(), SendCapabilities(attachments=True),
                 SendCapabilities(text=False, targets={'group': SendTarget('Group', 'room-42')})):
        assert caps.tool_schema(paths=False, file_ids=(), targets=True, limits=LIMITS) is None
    caps = SendCapabilities(attachments=True, text=False)
    tool = caps.tool_schema(paths=True, file_ids=(), targets=True, limits=LIMITS)
    assert set(tool['function']['parameters']['properties']) == {'paths'}


@pytest.mark.parametrize('name', ['chat_id', 'scope', 'channel', 'routing', 'channel_metadata', 'target', 'file_ids'])
def test_channel_options_cannot_override_framework_fields(name):
    from cota.channels.sending import SendCapabilities

    with pytest.raises(ValueError):
        SendCapabilities(parameters={name: {'type': 'string'}}).tool_schema(
            paths=False, file_ids=(), targets=True, limits=LIMITS)


def test_current_is_reserved_but_destination_ids_can_coincide_with_ordinary_words():
    from cota.channels.sending import SendCapabilities, SendTarget

    target = SendTarget('Main group conversation', 'group')
    with pytest.raises(ValueError):
        SendCapabilities(targets={'current': target})
    caps = SendCapabilities(targets={'main_chat': target})
    tool = caps.tool_schema(paths=False, file_ids=(), targets=True, limits=LIMITS)
    assert tool['function']['parameters']['properties']['target']['enum'] == ['current', 'main_chat']
