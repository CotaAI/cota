"""Append-only session facts and detached, fixed-length public views."""
from collections.abc import Sequence
from copy import deepcopy
import hashlib
import json

from cota.events.event import ENVELOPE, Event
from .references import EventIndex


def _encode(value):
    """Persisted hashes preserve JSON number representations, including 1 vs 1.0."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()


def digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


class EventHistory(Sequence):
    """Capture a prefix without copying the journal, even across an async save."""

    def __init__(self, events):
        self.__events = events
        self.__positions = range(len(events))

    def __len__(self):
        return len(self.__positions)

    def __getitem__(self, index):
        positions = self.__positions[index]
        if isinstance(index, slice):
            return tuple(deepcopy(self.__events[i]) for i in positions)
        return deepcopy(self.__events[positions])

    def __iter__(self):
        return (deepcopy(self.__events[i]) for i in self.__positions)


def persisted_events(events):
    """Stored sequence numbers must be exact, unlike unassigned live inputs."""
    for sequence, raw in enumerate(events, 1):
        event = Event.from_dict(raw.as_dict() if isinstance(raw, Event) else raw)
        if event.sequence != sequence:
            raise ValueError('Invalid event sequence in persisted history')
        yield event


class EventJournal(Sequence):
    """Private frozen facts, reference indexes and canonical JSON-array hashes."""

    def __init__(self):
        self._facts = []
        self.refs = EventIndex()
        self._hasher = hashlib.sha256(b'[')
        self._hashes = [digest([])]

    def __len__(self):
        return len(self._facts)

    def __getitem__(self, index):
        return self._facts[index]

    def __iter__(self):
        return iter(self._facts)

    def fork(self):
        """Share only immutable facts and hash strings with an execution branch."""
        branch = EventJournal()
        branch._facts = self._facts.copy()
        branch._hasher = self._hasher.copy()
        branch._hashes = self._hashes.copy()
        for fact in branch:
            branch.refs.add(fact)
        return branch

    def prepare(self, event):
        """Check all references without adding the fact or changing any index."""
        event.validate()
        if event.event_id in self.refs.by_id:
            raise ValueError(f'duplicate event_id: {event.event_id}')
        expected = len(self) + 1
        if event.sequence not in (None, 0, expected):
            raise ValueError(f'Expected event sequence {expected}')
        self.refs.validate(event)
        return event._frozen_copy(sequence=expected)

    def append(self, source, *, prepared=None):
        """Assign the caller's sequence only after projection and encoding succeed."""
        fact = self.prepare(source) if prepared is None else prepared
        encoded = _encode({key: getattr(fact, key) for key in ENVELOPE})
        source.sequence = fact.sequence
        if self._facts:
            self._hasher.update(b',')
        self._hasher.update(encoded)
        prefix = self._hasher.copy()
        prefix.update(b']')
        self._hashes.append(prefix.hexdigest())
        self._facts.append(fact)
        self.refs.add(fact)

    def digest(self, sequence=None):
        sequence = len(self) if sequence is None else sequence
        if type(sequence) is not int or not 0 <= sequence <= len(self):
            raise ValueError('Cannot edit or delete persisted event facts')
        return self._hashes[sequence]

    def write_set(self, start):
        # The Store can acknowledge any prefix of this detached write boundary.
        return {'events_hash': self.digest(), 'prefix_hashes': self._hashes[start:],
                'events': [event.as_dict() for event in self._facts[start:]]}

    def export(self):
        """Audit the complete stream independently of the live indexes."""
        index = EventIndex()
        records = []
        for event in persisted_events(self):
            if event.event_id in index.by_id:
                raise ValueError('duplicate event_id in persisted history')
            index.validate(event)
            index.add(event)
            records.append(event.as_dict())
        return records
