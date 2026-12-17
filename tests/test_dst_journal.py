"""DST history is immutable, indexed by run and recoverable from a single pass."""
from unittest.mock import patch

import pytest

from cota.dst import DST
from cota.events import BotUtterEvent, Event, ToolResultEvent, UserUtterEvent
from cota.store.snapshots import digest, make_snapshot
from cota.runtime.pi_trace import PiTraceRecorder


def start(run, call, **fields):
    return Event('tool_started', {'tool': 'read', 'tool_call_id': call, 'arguments': {}, **fields}, run_id=run)


def decision(request, *calls):
    content = [{'type': 'text', 'text': '正在查询'}]
    content.extend({'type': 'toolCall', 'id': call, 'name': 'read', 'arguments': {}} for call in calls)
    return {'request_id': request, 'request_sequence': 1, 'stop_reason': 'toolUse',
            'message': {'content': content, 'stop_reason': 'toolUse'}}


@pytest.mark.parametrize('cached', [False, True])
def test_single_pass_recovery_keeps_prefix_references_and_run_metadata(cached):
    dst = DST('s', None)
    user = UserUtterEvent('问题')
    dst.append_event(user)
    dst.append_event(Event('run_started', {'input_event_id': user.event_id}, run_id='r'))
    dst.record_run_skills('r', ['weather'])
    owner = start('r', 'a', llm=decision('q', 'a', 'b'))
    dst.append_event(owner)
    snap = make_snapshot(dst) if cached else None
    dst.append_event(BotUtterEvent('正在查询', run_id='r', llm_event_id=owner.event_id))
    dst.append_event(start('r', 'b', llm_event_id=owner.event_id))
    dst.append_event(ToolResultEvent('read', tool_call_id='b', result={'value': [1]}))
    raw = dst.as_dict()['events']
    restored = DST.from_events('s', iter(raw), snapshot=snap, run_metadata=dst.run_metadata)
    assert restored.as_dict() == dst.as_dict()
    assert restored.trace('r') == dst.trace('r')
    for i in range(len(raw) + 1):
        assert restored.event_hash(i) == digest(raw[:i])
    for event, error in [
        (start('r', 'b'), 'Duplicate tool call'),
        (BotUtterEvent('正在查询', run_id='r', llm_event_id=owner.event_id), 'Duplicate bot commentary'),
        (start('r', 'c', llm=decision('other', 'c')), 'already has an assistant carrier'),
    ]:
        with pytest.raises(ValueError, match=error):
            restored.append_event(event)
    assert restored.as_dict() == dst.as_dict()


def test_held_history_and_checkpoint_never_expand_after_an_append():
    dst = DST('s', None)
    for i in range(4):
        dst.append_event(UserUtterEvent(str(i)))
    view, checksum, _ = dst.execution_checkpoint()
    iterator = iter(view)
    dst.append_event(BotUtterEvent('later'))
    assert len(view) == 4
    assert [e.text for e in iterator] == list('0123')
    assert [e.text for e in view[::-2]] == ['3', '1']
    assert view[-1].text == '3'
    assert view[4:] == ()
    with pytest.raises(IndexError):
        _ = view[4]
    assert checksum == dst.event_hash(len(view))


def test_current_tool_lookup_is_scoped_detached_and_does_not_copy_other_events():
    dst = DST('s', None)
    for run in ['old', 'new']:
        dst.append_event(Event('run_started', {}, run_id=run))
        dst.append_event(start(run, 'same'))
        if run == 'old':
            dst.append_event(Event('run_finished', {'status': 'interrupted'}))
    dst.append_event(ToolResultEvent('read', run_id='old', tool_call_id='same', result='late'))
    dst = DST.from_events('s', dst.events, snapshot=make_snapshot(dst))
    recorder = PiTraceRecorder(dst)
    with patch.object(DST, 'events', property(lambda _: pytest.fail('scanned history'))):
        assert dst.tool_event('same', 'tool_result') is None
        event = recorder.require_started('same', 'read', {})
        assert event.run_id == 'new'
        assert recorder.tool_source('same') == event.event_id
        event.payload['arguments']['edited'] = True
        assert dst.get_event(event.event_id).payload['arguments'] == {}
        assert dst.tool_event('same', 'tool_started').payload['arguments'] == {}


def test_rejected_fact_leaves_hash_indexes_and_state_unchanged():
    dst = DST('s', None)
    dst.append_event(Event('run_started', {}, run_id='r'))
    before = dst.as_dict()
    fact = start('r', 'a')
    fact.payload['arguments']['value'] = '\ud800'
    with pytest.raises(ValueError):
        dst.append_event(fact)
    assert fact.sequence is None
    assert dst.as_dict() == before
    assert dst.event_hash() == digest(before['events'])
    fact.payload['arguments'].clear()
    dst.append_event(fact)
    assert dst.event_hash() == digest(dst.as_dict()['events'])


def test_snapshot_does_not_hide_invalid_reference_in_covered_prefix():
    dst = DST('s', None)
    dst.append_event(UserUtterEvent('hello'))
    dst.append_event(Event('run_started', {'input_event_id': dst.latest_user_event.event_id}, run_id='r'))
    raw = dst.as_dict()['events']
    snap = make_snapshot(dst)
    raw[1]['payload']['input_event_id'] = 'missing'
    snap['events_hash'] = digest(raw)
    snap.pop('checksum')
    snap['checksum'] = digest(snap)
    with pytest.raises(ValueError, match='input_event_id'):
        DST.from_events('s', raw, snapshot=snap)


def test_rejected_transition_can_be_retried_after_current_run_finishes():
    dst = DST('s', None)
    dst.append_event(Event('run_started', {}, run_id='r1'))
    next_run = Event('run_started', {}, run_id='r2')
    with pytest.raises(ValueError, match='still running'):
        dst.append_event(next_run)
    assert next_run.sequence is None
    dst.append_event(Event('run_finished', {'status': 'completed'}))
    dst.append_event(next_run)
    assert dst.execution_start.event_id == next_run.event_id
    assert next_run.sequence == 3


def test_deferred_inputs_and_summary_stay_ordered_across_every_snapshot_boundary():
    dst = DST('s', None)
    events = [
        UserUtterEvent('earlier', event_id='earlier'),
        UserUtterEvent('trigger', event_id='trigger'),
        UserUtterEvent('later', event_id='later'),
        Event('run_started', {'input_event_id': 'trigger', 'context_input_id': 'trigger'}, run_id='r'),
        Event('context_compaction', {'replaced_message_ids': ['earlier'], 'summary': 'summary'}),
        UserUtterEvent('pending', event_id='pending'),
        BotUtterEvent('reply', event_id='reply'),
        Event('run_finished', {'status': 'completed'}),
    ]
    snapshots = [make_snapshot(dst)]
    for event in events:
        dst.append_event(event)
        snapshots.append(make_snapshot(dst))
    assert [m['cotaEventId'] for m in dst.context_messages[1:]] == ['trigger', 'reply', 'later', 'pending']
    assert dst.deferred_input_ids() == set()
    for snap in snapshots:
        restored = DST.from_events('s', iter(dst.events), snapshot=snap)
        assert restored.state_dict() == dst.state_dict()
        assert restored.build_history_messages() == dst.build_history_messages()
        assert restored.session_summary() == 'messages: 5'
        assert [e.text for e in restored.utterances] == ['earlier', 'trigger', 'later', 'pending', 'reply']


def test_write_set_contains_detached_hashes_relative_to_the_saved_prefix():
    dst = DST('s', None)
    dst.append_event(UserUtterEvent('first'))
    dst.mark_persisted(revision=1, sequence=1)
    dst.append_event(BotUtterEvent('second'))
    data = dst.commit_data()
    assert data['prefix_hashes'] == [dst.event_hash(1), dst.event_hash(2)]
    data['prefix_hashes'].clear()
    assert dst.event_hash() == digest(dst.as_dict()['events'])


def test_current_input_execution_branch_shares_no_mutable_state_or_store_cursor():
    from cota.group import execution_view
    dst = DST('s', None)
    dst.update_user('alice', {'prefs': [1]})
    dst.append_event(Event('run_started', {}, run_id='r'))
    dst.record_run_skills('r', ['weather'])
    dst.append_event(start('r', 'a'))
    dst.append_event(UserUtterEvent('next', event_id='u'))
    dst.mark_persisted(revision=3, sequence=4, snapshot_sequence=4)
    before = dst.as_dict()
    with patch.object(DST, 'from_events', side_effect=AssertionError('unexpected replay')):
        branch, through, boundary = execution_view(dst, 'u')
    assert (through, boundary) == (4, 'u')
    assert branch.commit_data()['base_sequence'] == branch.commit_data()['snapshot_sequence'] == 0
    assert branch.as_dict() == {**before, 'revision': 0}
    assert branch.event_hash() == dst.event_hash()
    branch.append_event(ToolResultEvent('read', tool_call_id='a', result='done'))
    branch.update_user('bob', {})
    branch.append_event(Event('run_finished', {'status': 'completed'}))
    branch.append_event(Event('run_started', {}, run_id='other'))
    branch.record_run_skills('other', [])
    assert dst.as_dict() == before
    assert dst.tool_event('a', 'tool_result') is None
    dst.append_event(UserUtterEvent('later'))
    assert branch.latest_user_text() == 'next'
    for tracker in (branch, dst):
        assert tracker.event_hash() == digest(tracker.as_dict()['events'])
        assert DST.from_events('s', tracker.events).state_dict() == tracker.state_dict()
