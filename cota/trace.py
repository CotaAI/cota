"""Pure, conservative projections of event history and resource provenance.

Reads prove that a document was read, not that instructions were followed.
Policy authoring is independent of execution history.
"""
from copy import deepcopy

from cota.events import Event, EventType
from cota.events.utils.resources import skill_read_name
from cota.events.utils.references import CALL_TYPES, EventIndex


def validate_event_references(event, events, *, event_map=None):
    """Validate one event against a standalone prefix supplied by a caller."""
    index = EventIndex()
    for previous in events:
        index.add(previous)
    if event_map is not None:
        index.by_id = event_map
    index.validate(event)


def build_trace(events, run_id):
    """Build a detached trace from execution facts."""
    if not isinstance(run_id, str) or not run_id:
        raise ValueError('run_id must be a nonempty string')
    facts = [e if isinstance(e, Event) else Event.from_dict(e) for e in events]
    trace = {'schema_version': 1, 'run_id': run_id, 'status': 'unknown',
             'input_event_id': None, 'skills': [], 'skill_history': [],
             'calls': [], 'outputs': [],
             'resources': [], 'events': []}
    first = next((i for i, e in enumerate(facts) if e.run_id == run_id), len(facts))
    trace['skill_history'] = [e.as_dict() for e in facts[:first]
                              if skill_read_name(e) and e.run_id != run_id]
    calls = {}
    index = EventIndex()
    for event in facts:
        if event.run_id == run_id:
            event.validate()
            index.validate(event)
        index.add(event)
        if event.run_id != run_id:
            continue
        payload = event.payload
        trace['events'].append(event.as_dict())
        if event.type == EventType.RUN_STARTED:
            trace['status'] = 'running'
            trace['input_event_id'] = payload.get('input_event_id')
            if 'delegation' in payload:
                trace['delegation'] = deepcopy(payload['delegation'])
        elif event.type == EventType.RUN_FINISHED:
            trace['status'] = payload['status']
            trace['error_type'] = payload.get('error_type')
        elif event.type == EventType.BOT_UTTER:
            trace['outputs'].append(event.as_dict())
        elif event.type in CALL_TYPES:
            call_id = payload['tool_call_id']
            call = calls.setdefault(call_id, {
                'run_id': run_id, 'tool_call_id': call_id, 'tool': payload['tool'],
                'started': False, 'finished': False,
                'status': 'pending', 'event_ids': [],
            })
            call['event_ids'].append(event.event_id)
            if 'arguments' in payload:
                call['arguments'] = deepcopy(payload['arguments'])
            if event.type == EventType.TOOL_STARTED:
                call['started'] = True
                call['start_event_id'] = event.event_id
                if 'delegation' in payload:
                    call['delegation'] = deepcopy(payload['delegation'])
            elif event.type == EventType.TOOL_RESULT:
                if skill_read_name(event):
                    trace['skills'].append(event.as_dict())
                elif event.tool == 'read':
                    trace['resources'].append(event.as_dict())
                call['finished'] = True
                call['result_event_id'] = event.event_id
                for key in ('result', 'content', 'duration_ms', 'status'):
                    if key in payload:
                        call[key] = deepcopy(payload[key])
    trace['calls'] = list(calls.values())
    return trace
