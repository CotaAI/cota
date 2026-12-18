"""A quiet group should not pay for a full execution context on every message."""
from unittest.mock import AsyncMock, patch

import pytest

from cota.dst import DST
from cota.events import BotUtterEvent, Event, UserUtterEvent
from cota.events.utils.history import digest
from cota.store import MemoryStore, SQLStore, StoreConflict
from tests.test_group_conversation import group_app


@pytest.fixture(params=['memory', 'sqlite'])
def store(request, tmp_path):
    value = (MemoryStore(snapshot_interval=2) if request.param == 'memory' else
             SQLStore(db=str(tmp_path / 'group.db'), snapshot_interval=2))
    yield value
    if isinstance(value, SQLStore):
        value.close()


def utterance(text):
    return UserUtterEvent(text, metadata={'mode': 'group', 'sender_id': 'alice'})


async def test_passive_and_negative_decision_never_restore_dst(store, mock_agent):
    async with group_app(mock_agent, store) as app:
        with patch.object(store, '_read', side_effect=AssertionError('full session read')) as read:
            for i in range(35):
                sub = await app.submit(session_id='g', user_id='alice', text=f'line {i}', message_id=str(i))
                assert (await sub.wait_receipt())['status'] == 'recorded'
            mock_agent.dialogue['response'] = 'proactive'
            app.group.judge.decide = AsyncMock(return_value=False)
            sub = await app.submit(session_id='g', user_id='bob', text='latest', message_id='last')
            assert (await sub.wait_receipt())['status'] == 'recorded'
            app.group.judge.decide.assert_awaited_once()
            view = app.group.judge.decide.await_args.args[0]
            assert [e.text for e in view.utterances] == [f'line {i}' for i in range(12, 35)] + ['latest']
            read.assert_not_awaited()
        assert len((await store.load('g')).events) == 36


async def test_cooldown_outlives_recent_message_window(store, mock_agent):
    dst = DST('g', None)
    dst.append_event(utterance('first'))
    dst.append_event(BotUtterEvent('a recent answer'))
    for i in range(30):
        dst.append_event(utterance(str(i)))
    await store.save(dst)
    async with group_app(mock_agent, store, response='proactive') as app:
        app.group.judge.decide = AsyncMock(return_value=True)
        with patch.object(store, '_read', side_effect=AssertionError('unexpected replay')) as read:
            sub = await app.submit(session_id='g', user_id='bob', text='more')
            assert (await sub.wait_receipt())['status'] == 'recorded'
            app.group.judge.decide.assert_not_awaited()
            read.assert_not_awaited()


async def test_group_append_preserves_snapshot_hash_and_revision(store):
    dst = DST('g', None)
    dst.append_event(utterance('first'))
    dst.append_event(BotUtterEvent('answer'))
    await store.save(dst)
    snapshot = await store.snapshot('g')
    assert snapshot['last_sequence'] == 2
    source = utterance('new')
    with patch.object(store, '_read', side_effect=AssertionError('full session read')):
        result = await store.append_conversation_event('g', source)
        assert source.sequence is None and result['sequence'] == 3
        result['payload']['text'] = 'changed'
        with pytest.raises(ValueError, match='duplicate event_id'):
            await store.append_conversation_event('g', source)
        await store.append_conversation_event('g', utterance('newer'))
    assert await store.snapshot('g') == snapshot
    events = await store.events('g')
    assert events[2]['payload']['text'] == 'new'
    meta = await store.session_metadata('g')
    assert meta['revision'] == 3 and meta['events_hash'] == digest(events)
    assert (await store.load('g')).state_dict() == DST.from_events('g', events).state_dict()
    dst.append_event(utterance('stale'))
    with pytest.raises(StoreConflict):
        await store.save(dst)


async def test_reopened_group_reuses_prefix_after_first_append(tmp_path):
    path = str(tmp_path / 'reopened.db')
    for text in ('before restart', 'after restart'):
        store = SQLStore(db=path)
        try:
            with patch.object(store, '_read', side_effect=AssertionError('full session read')):
                await store.append_conversation_event('g', utterance(text))
                await store.append_conversation_event('g', utterance('next'))
            assert (await store.load('g')).latest_user_text() == 'next'
        finally:
            store.close()


async def test_stale_prefix_refreshes_across_store_instances(tmp_path):
    path = str(tmp_path / 'shared.db')
    first, second = SQLStore(db=path), SQLStore(db=path)
    try:
        await first.append_conversation_event('g', utterance('one'))
        await second.append_conversation_event('g', utterance('two'))
        await first.append_conversation_event('g', utterance('three'))
        assert [e.text for e in (await second.load('g')).events] == ['one', 'two', 'three']

        commit = first._commit_group_input

        async def competing_write(metadata, row):
            await second.append_conversation_event('g', utterance('other'))
            await commit(metadata, row)

        with patch.object(first, '_commit_group_input', competing_write), pytest.raises(StoreConflict):
            await first.append_conversation_event('g', utterance('loser'))
        await first.append_conversation_event('g', utterance('retry'))
        assert [e.text for e in (await first.load('g')).events] == ['one', 'two', 'three', 'other', 'retry']
    finally:
        first.close()
        second.close()


async def test_cold_scan_is_bounded_and_does_not_bless_corrupt_history(tmp_path):
    path = str(tmp_path / 'cold.db')
    store = SQLStore(db=path)
    dst = DST('g', None)
    for i in range(300):
        dst.append_event(utterance(str(i)))
    await store.save(dst)
    store.close()

    store = SQLStore(db=path)
    try:
        with patch.object(store, 'events', wraps=store.events) as pages:
            await store.append_conversation_event('g', utterance('after restart'))
            assert pages.await_count == 2
            await store.append_conversation_event('g', utterance('warm'))
            assert pages.await_count == 2
        metadata = await store.session_metadata('g')
        table = store.SQLEvent.__table__
        with store.engine.begin() as conn:
            conn.execute(table.update().where(table.c.sequence == 1).values(source='changed'))
    finally:
        store.close()

    store = SQLStore(db=path)
    try:
        with pytest.raises(ValueError, match='stream'):
            await store.append_conversation_event('g', utterance('must not commit'))
        assert await store.session_metadata('g') == metadata
    finally:
        store.close()


def test_failed_sequence_assignment_cannot_change_next_append_digest():
    dst = DST('g', None)
    with pytest.raises(TypeError, match='immutable'):
        dst.append_event(utterance('already sealed').freeze())
    dst.append_event(utterance('only committed fact'))
    assert dst.event_hash() == digest([e.as_dict() for e in dst.events])


@pytest.mark.parametrize(('count', 'width'), [(400, 40), (12, 2500)])
async def test_long_group_backlog_keeps_trigger_and_replays_without_losing_facts(mock_agent, count, width):
    mock_agent._llm_mock.context_window = 5000
    mock_agent.dialogue.update(prompt='Help the group.', compaction={'reserve_tokens': 1000, 'keep_recent_tokens': 1000})
    store = MemoryStore(snapshot_interval=2)
    async with group_app(mock_agent, store) as app:
        dst = DST('g', mock_agent)
        dst.append_event(utterance('previous request'))
        dst.append_event(BotUtterEvent('previous answer'))
        for i in range(count):
            dst.append_event(utterance(f'background-{i}: ' + 'x' * width))
        await store.save(dst)
        sub = await app.submit(user_id='bob', session_id='g', text='current question', mentioned=True)
        assert (await sub.wait_receipt())['status'] == 'completed'
        requests = [str(c.kwargs['messages']) for c in mock_agent._llm_mock.generate_chat.await_args_list]
        assert 'current question' in requests[-1] and f'background-{count - 1}:' in requests[-1]
        assert 'previous answer' in requests[0] and 'background-0:' not in str(requests)
        facts = await store.events('g', limit=1000)
        assert sum(e['type'] == 'user_utter' for e in facts) == count + 2
        start = next(e for e in facts if e['type'] == 'run_started')
        assert start['payload']['group_history_omitted'] == count - (64 if width == 40 else 6)
        loaded = await store.load('g', agent=mock_agent)
        replay = DST.from_events('g', facts, agent=mock_agent, run_metadata=loaded.run_metadata)
        assert replay.state_dict() == loaded.state_dict()
        assert 'background-0:' not in str(loaded.context_messages)
        assert 'background-0:' in str(loaded.extract_messages())


@pytest.mark.parametrize('proactive', [False, True])
async def test_unchanged_execution_needs_one_restore(mock_agent, store, proactive):
    async with group_app(mock_agent, store, response='proactive' if proactive else 'passive') as app:
        app.group.judge.decide = AsyncMock(return_value=True)
        with patch.object(store, 'load', wraps=store.load) as load:
            sub = await app.submit(user_id='bob', session_id='g', text='help', mentioned=not proactive)
            assert (await sub.wait_receipt())['status'] == 'completed'
            assert load.await_count == 1


async def test_stale_base_preserves_new_input_outside_group_window(store):
    for text in ('old', 'recent', 'trigger'):
        row = await store.append_conversation_event('g', utterance(text))
    base = await store.load('g')
    branch = base.fork_execution()
    later = await store.append_conversation_event('g', utterance('arrived later'))
    branch.append_event(Event('run_started', {'input_event_id': row['event_id'], 'mode': 'group',
                                              'group_history_omitted': 1}, run_id='r'))
    await store.save_execution(branch, base=base)
    current = await store.load('g')
    assert current.deferred_input_ids() == {later['event_id']}
    assert current.context_messages[:-1] == branch.context_messages
    assert [e.text for e in current.utterances] == ['old', 'recent', 'trigger', 'arrived later']


def test_group_window_cannot_remove_previous_summary_or_trigger():
    dst = DST('g', None)
    first, trigger = utterance('earlier'), utterance('help')
    dst.append_event(first)
    dst.append_event(Event('run_started', {'input_event_id': first.event_id, 'mode': 'group'}, run_id='r'))
    dst.append_event(Event('context_compaction', {'summary': 'earlier summary',
                                                 'replaced_message_ids': [first.event_id]}, run_id='r'))
    dst.append_event(Event('run_finished', {'status': 'completed'}, run_id='r'))
    dst.append_event(utterance('background'))
    dst.append_event(trigger)
    start = {'input_event_id': trigger.event_id, 'mode': 'group'}
    with pytest.raises(ValueError, match='omission'):
        dst.append_event(Event('run_started', {**start, 'group_history_omitted': 2}, run_id='next'))
    dst.append_event(Event('run_started', {**start, 'group_history_omitted': 1}, run_id='next'))
    summary, question = dst.context_messages
    assert summary['cotaCompaction'] and question['cotaEventId'] == trigger.event_id
