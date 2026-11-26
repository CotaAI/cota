"""Identifiers for delegation links kept in the existing event streams."""

SESSION_PREFIX = 'delegate:'


def is_delegated_session(session_id):
    return isinstance(session_id, str) and session_id.lower().startswith(SESSION_PREFIX)


def validate_delegation(link, *, child):
    keys = {'bot', 'session_id', 'run_id'} if child else {'bot', 'parent'}
    if not isinstance(link, dict) or set(link) - {'version'} != keys:
        raise ValueError('Invalid delegation link')
    strings = link.keys() - {'parent'}
    if any(not isinstance(link[key], str) or not 0 < len(link[key].strip()) <= 255 for key in strings):
        raise ValueError('Invalid delegation identifiers')
    if child:
        if not is_delegated_session(link['session_id']):
            raise ValueError('Delegation session requires the reserved namespace')
    else:
        parent = link['parent']
        if (not isinstance(parent, dict) or set(parent) != {'session_id', 'run_id', 'tool_event_id'}
                or any(not isinstance(value, str) or not 0 < len(value.strip()) <= 255 for value in parent.values())):
            raise ValueError('Invalid delegation parent')
