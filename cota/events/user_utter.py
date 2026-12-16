"""User utterance event."""
from cota.events.event import EventType
from cota.events.event import Event


class UserUtterEvent(Event):
    _event_type = EventType.USER_UTTER
    def __init__(self, text: str, metadata=None, *, attachments=None, context=None, **kw):
        payload = {'text': text, 'metadata': metadata or {}}
        if context is not None:
            payload['context'] = context
        if attachments is not None:
            from cota.files import validate_attachments
            attachments = validate_attachments(attachments)
        if attachments:
            payload['attachments'] = attachments
        super().__init__(EventType.USER_UTTER, payload, **kw)

    def _validate_payload(self):
        if 'context' in self.payload:
            from cota.inputs import input_context
            input_context(self.payload['context'])
        if 'attachments' in self.payload:
            from cota.files import validate_attachments
            validate_attachments(self.payload['attachments'])
        return {'text': str}
