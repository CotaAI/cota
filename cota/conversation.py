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
