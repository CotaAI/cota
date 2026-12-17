"""Public message projection shared by application and channel adapters."""


def visible_text(payload):
    if (payload.get('metadata') or {}).get('source') == 'runtime_error':
        return '抱歉，处理时遇到错误，请稍后重试。'
    return payload['text']


def message_record(session_id, event):
    """Public conversation projection; tool data, prompts and DST stay private."""
    payload = event['payload']
    metadata = payload.get('metadata') or {}
    request_id = (payload.get('llm') or {}).get('request_id') or metadata.get('request_id')
    return {'type': 'message', 'session_id': session_id, 'event_id': event['event_id'],
            'sequence': event['sequence'], 'timestamp': event['timestamp'], 'role': 'user' if event['type'] == 'user_utter' else 'bot',
            'text': visible_text(payload), 'message_id': metadata.get('message_id'),
            **({'request_id': request_id} if request_id and event['type'] == 'bot_utter' else {}),
            **({'attachments': payload['attachments']} if payload.get('attachments') else {}),
            **({key: metadata[key] for key in ('sender_id', 'sender_name', 'mentioned', 'reply_to')
                if key in metadata} if metadata.get('mode') == 'group' else {})}


async def _last_sequence(store, session_id):
    metadata = await store.session_metadata(session_id)
    return (metadata or {}).get('last_sequence', 0)


async def history(store, session_id, after, limit, until):
    """Advance by event sequence, including pages containing only tool activity."""
    last = await _last_sequence(store, session_id)
    if until is not None:
        last = min(last, until)
    if after > last:
        raise ValueError('History cursor is ahead of this conversation')
    # Store sequences are contiguous. Bound the event window before filtering
    # to messages so reconnects never skip a delayed reply or read tool bodies.
    cursor = min(after + limit, last)
    events = await store.utterances(session_id, after=after, before=cursor + 1, limit=limit)
    return {'messages': [message_record(session_id, e) for e in events],
            'cursor': cursor, 'through': last, 'has_more': cursor < last}


async def message_page(store, session_id, before, limit):
    through = await _last_sequence(store, session_id)
    end = min(before, through + 1) if before is not None else through + 1
    events = [] if end == 0 else await store.utterances(
        session_id, before=end, latest=True, limit=limit + 1)
    messages = [message_record(session_id, event) for event in reversed(events[:limit])]
    return {'messages': messages, 'through': through,
            'cursor': messages[0]['sequence'] if messages else 0, 'has_more': len(events) > limit}


async def summary(store, session_id, after, exclude_sender):
    through = await _last_sequence(store, session_id)
    events = await store.utterances(session_id, before=through + 1, latest=True, limit=1)
    last = message_record(session_id, events[0]) if events else None
    unread = await store.message_count(session_id, after=after, through=through,
                                       exclude_sender=exclude_sender)
    return {'last_message': last, 'last_active': last['timestamp'] if last else None,
            'unread': unread, 'through': through}
