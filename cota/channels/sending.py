"""Channel-declared delivery capabilities for one triggering input."""

from copy import deepcopy
from dataclasses import dataclass, field
import re
from typing import Any

from jsonschema import Draft7Validator
from jsonschema.exceptions import SchemaError

from cota.events.utils import _json_native
from cota.files import FileStorage


_SYMBOL = re.compile(r'[a-zA-Z][a-zA-Z0-9_-]*')
_MIME = re.compile(r'[\w.+-]+/(?:[\w.+-]+|\*)|\*/\*')
_FRAMEWORK_FIELDS = {
    'text', 'paths', 'file_ids', 'target', 'metadata', 'attachments', 'media', 'content',
    'channel', 'scope', 'chat_id', 'route', 'routing', 'delivery_target', 'channel_metadata',
    'sender', 'sender_id', 'user_id', 'recipient_id', 'session_id', 'event_id', 'run_id',
    'request_id', 'sequence', 'source', 'send_target', 'send_options',
}


@dataclass(frozen=True)
class SendTarget:
    """A named destination within the adapter's scope. Only description is public."""

    description: str
    chat_id: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError('Send target requires a public description')
        if not isinstance(self.chat_id, str) or not self.chat_id.strip() or len(self.chat_id) > 255:
            raise ValueError('Send target requires a chat_id of 1 to 255 characters')
        if not isinstance(self.metadata, dict) or not _json_native(self.metadata):
            raise ValueError('Send target metadata must be a JSON object')


@dataclass(frozen=True)
class SendCapabilities:
    """Adapter contract. Targets and option schemas are specific to the triggering input."""

    text: bool = True
    attachments: bool = False
    mime_types: tuple[str, ...] = ()
    targets: dict[str, SendTarget] = field(default_factory=dict)
    parameters: dict[str, dict] = field(default_factory=dict)
    max_file_bytes: int | None = None

    def __post_init__(self):
        if type(self.text) is not bool or type(self.attachments) is not bool:
            raise ValueError('Send capabilities text and attachments must be boolean')
        if self.max_file_bytes is not None and (type(self.max_file_bytes) is not int or self.max_file_bytes < 1):
            raise ValueError('Channel max_file_bytes must be a positive integer')
        if not isinstance(self.mime_types, (tuple, list)) or any(
            not isinstance(mime, str) or not _MIME.fullmatch(mime) for mime in self.mime_types
        ):
            raise ValueError('Send MIME types must be exact types or type/* patterns')
        if not isinstance(self.targets, dict) or any(
            not isinstance(name, str) or not _SYMBOL.fullmatch(name) or name == 'current'
            or not isinstance(target, SendTarget) for name, target in self.targets.items()
        ):
            raise ValueError('Send targets must map alternative symbolic names to SendTarget')
        if not isinstance(self.parameters, dict) or not _json_native(self.parameters):
            raise ValueError('Send option schemas must be a JSON object')
        for name, schema in self.parameters.items():
            if not _SYMBOL.fullmatch(name) or name in _FRAMEWORK_FIELDS or name in {'thread_id', 'reply_to', 'message_id'}:
                raise ValueError(f'Reserved or invalid send parameter name: {name}')
            try:
                Draft7Validator.check_schema(schema)
            except SchemaError as error:
                raise ValueError(f'Invalid send parameter schema for {name}: {error.message}') from None

    def accepts_mime(self, mime: str) -> bool:
        """Empty mime_types accepts any attachment. A type/* entry accepts its subtypes."""
        if not self.attachments or not isinstance(mime, str) or not _MIME.fullmatch(mime) or '*' in mime:
            return False
        mime = mime.lower()
        matches = {mime, mime.split('/')[0] + '/*', '*/*'}
        return not self.mime_types or any(pattern.lower() in matches for pattern in self.mime_types)

    def accepts_attachment(self, ref: dict) -> bool:
        return (self.accepts_mime(ref['mime_type'])
                and (self.max_file_bytes is None or ref['size'] <= self.max_file_bytes))

    def tool_schema(self, *, paths: bool, file_ids: tuple[str, ...], targets: bool, limits: dict) -> dict | None:
        """Build the complete public tool declaration within the host's permissions."""
        properties = {}
        if self.text:
            properties['text'] = {'type': 'string', 'maxLength': 32768, 'description': 'Message text or file caption.'}
        choices = []
        description = ('Send a separate message through this channel. Ordinary text replies to the current '
                       'conversation use the final response. Success confirms submission for delivery.')
        if self.attachments and (paths or file_ids):
            if not isinstance(limits, dict):
                raise ValueError('File limits must be an object')
            bounds = {**FileStorage.capabilities(), **limits}
            count, size = bounds['max_attachments'], bounds['max_file_bytes']
            if any(type(value) is not int or not 1 <= value < 2**53 for value in (count, size)):
                raise ValueError('File limits must be positive safe integers')
            if self.max_file_bytes is not None:
                size = min(size, self.max_file_bytes)
            description += f' Send up to {count} attachments in total, each at most {size} bytes.'
            if self.mime_types:
                description += f' Accepted MIME types: {", ".join(self.mime_types)}.'
            array = {'type': 'array', 'minItems': 1, 'maxItems': count}
            if paths:
                properties['paths'] = {**array, 'items': {'type': 'string', 'minLength': 1},
                                       'description': 'Paths to existing files in the workspace.'}
                choices.append({'required': ['paths']})
            if file_ids:
                properties['file_ids'] = {**array, 'uniqueItems': True, 'items': {'type': 'string', 'enum': list(file_ids)},
                                          'description': 'File IDs from the triggering message.'}
                choices.append({'required': ['file_ids']})

        if targets and self.targets:
            labels = ', '.join(f'{name} ({target.description})' for name, target in self.targets.items())
            properties['target'] = {'type': 'string', 'enum': ['current', *self.targets],
                                    'description': f'Defaults to the current conversation. Alternatives: {labels}.'}
            if self.text:
                choices.append({'required': ['target', 'text'], 'properties': {
                    'target': {'enum': list(self.targets)}, 'text': {'pattern': r'\S'}}})
        if targets and self.parameters:
            properties.update(deepcopy(self.parameters))
            if self.text:
                choices.extend({'required': [name, 'text'], 'properties': {'text': {'pattern': r'\S'}}}
                               for name in self.parameters)
        if not choices:
            return None
        schema = {'type': 'object', 'properties': properties, 'additionalProperties': False}
        if len(choices) == 1 and set(choices[0]) == {'required'}:
            schema.update(choices[0])
        else:
            schema['anyOf'] = choices
        return {'type': 'function', 'function': {'name': 'send_message', 'description': description,
                                                'parameters': schema}}

    def validate_call(self, args: dict, schema: dict) -> str:
        """Validate the actual arguments against the advertised schema and return the target symbol."""
        validator = Draft7Validator(schema['function']['parameters'])
        error = next(validator.iter_errors(args), None)
        if error is not None:
            raise ValueError(f'Invalid send_message arguments: {error.message}')
        return args.get('target', 'current')
