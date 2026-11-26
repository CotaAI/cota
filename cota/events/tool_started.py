"""Tool started event."""
from cota.events.event import Event, EventType
from cota.events.utils.delegation import validate_delegation


class ToolStartedEvent(Event):
    _event_type = EventType.TOOL_STARTED

    def _validate_payload(self):
        p = self.payload
        if set(p) - {'tool_call_id', 'tool', 'arguments', 'requested_arguments', 'llm', 'llm_event_id', 'delegation'}:
            raise ValueError('Unexpected tool_started fields; outcomes belong on tool_result')
        if 'delegation' in p:
            validate_delegation(p['delegation'], child=True)
            if p['delegation']['bot'] != p.get('tool'):
                raise ValueError('Delegation must match its tool name')
        if 'requested_arguments' in p:
            from cota.events.utils import _same
            requested = p['requested_arguments']
            if (not isinstance(requested, dict) or _same(requested, p.get('arguments'))
                    or not ('llm' in p or 'llm_event_id' in p)):
                raise ValueError('requested_arguments requires a distinct proposal and its model source')
        return {'tool_call_id': str, 'tool': str, 'arguments': dict}
