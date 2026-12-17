"""Indexes of earlier facts for live append, replay and independent trace validation."""
from cota.events.event import EventType
from .assistant import validate_carrier_links

CALL_TYPES = (EventType.TOOL_STARTED, EventType.TOOL_RESULT)


class EventIndex:
    """All entries point to existing facts. Validation never reserves an ID."""

    def __init__(self):
        self.by_id = {}
        self.runs = {}
        self.utterances = []
        self.calls = {}
        self._seen_runs = set()
        self._requests = set()
        self._sequences = set()
        self._proposals = {}
        self._commentary = set()

    def add(self, event):
        p, run, kind = event.payload, event.run_id, event.type
        self.by_id[event.event_id] = event
        if run:
            self._seen_runs.add(run)
        if kind == EventType.RUN_STARTED:
            self.runs[run] = event
        elif kind in CALL_TYPES:
            self.calls[run, p['tool_call_id'], kind] = event
        elif kind in (EventType.USER_UTTER, EventType.BOT_UTTER):
            self.utterances.append(event)
            if kind == EventType.BOT_UTTER and 'llm_event_id' in p:
                self._commentary.add(p['llm_event_id'])
        if llm := p.get('llm'):
            self._requests.add(llm['request_id'])
            self._sequences.add((run, llm['request_sequence']))
            for block in llm.get('message', {}).get('content', ()):
                if block['type'] == 'toolCall':
                    self._proposals.setdefault((run, block['id']), event.event_id)

    def validate(self, event):
        p, run, kind = event.payload, event.run_id, event.type
        if llm := p.get('llm'):
            if llm['request_id'] in self._requests or (run, llm['request_sequence']) in self._sequences:
                raise ValueError('Model request already has an assistant carrier')
        if kind == EventType.TOOL_STARTED:
            call = p['tool_call_id']
            owner = self._proposals.get((run, call))
            if owner and p.get('llm_event_id') != owner and (run, call, kind) not in self.calls:
                raise ValueError('A proposed tool call must reference its original assistant carrier')
        validate_carrier_links(event, self.by_id, self._commentary)
        if kind in CALL_TYPES:
            call = p['tool_call_id']
            for phase in CALL_TYPES:
                previous = self.calls.get((run, call, phase))
                if previous and previous.tool != event.tool:
                    raise ValueError('Call phases must retain the same tool identity')
            if (run, call, kind) in self.calls:
                raise ValueError(f'Duplicate tool call: duplicate {kind} for {call}')
        if kind == EventType.RUN_STARTED:
            for key in ('input_event_id', 'context_input_id'):
                if p.get(key) is not None:
                    ref = self.by_id.get(p[key])
                    if ref is None or ref.type != EventType.USER_UTTER:
                        raise ValueError(f'run_started {key} must reference an existing user event')
            previous = p.get('previous_run_id')
            if previous is not None and (previous == run or previous not in self._seen_runs):
                raise ValueError('run_started previous_run_id must reference an existing prior run')
