"""Event-derived conversation state for one session.

Live state mutations emit facts and use the same apply_event reducer as replay.
Store persists the facts and caches state snapshots. Agent resources and database
revisions are injected separately; replay never performs external operations.
"""

import json
import re
import logging
import hashlib
from copy import deepcopy
from typing import Text, List, Dict, Any, Optional, TYPE_CHECKING

from cota.events import Event, EventType
from cota.events.utils.immutable import freeze_json
from cota.run_metadata import RunMetadataConflict, validate_run_metadata, validate_run_metadata_for_ids

if TYPE_CHECKING:
    from cota.agent import Agent
    from cota.executor.user_memory import UserMemory

logger = logging.getLogger(__name__)
_UNSET = object()


class DST:
    """Dialogue State Tracker — tracks all state for one conversation session."""

    def __init__(
        self,
        session_id: Text,
        agent: "Agent",
        user_id: Optional[Text] = None,
    ) -> None:
        self.session_id = session_id
        self.agent = agent

        self._user_id = None
        self._events = ()
        self._run_ids = set()
        self._event_ids = set()
        self._event_map = {}
        self._latest_user_event = None
        self._latest_bot_event = None
        self._user_context = {}
        self._active_skill = None
        self._execution = {}
        self._context_messages = freeze_json([])
        self._created_at = None
        self._updated_at = None
        # Store metadata, not conversation state. Never used by the reducer.
        self.revision = 0
        self._run_metadata = {}
        # Canonical JSON-array hashes are advanced once at the reducer boundary.
        # They retain the existing on-disk digest format, without re-reading old
        # payloads (which may contain images) on every checkpoint.
        self._event_hasher = hashlib.sha256(b'[')
        self._event_hashes = [self._event_hasher.copy()]
        self._persisted_sequence = 0
        self._snapshot_sequence = 0
        self._seal_state()
        if user_id is not None:
            self.user_id = user_id

    @property
    def events(self):
        from cota.events.utils.history import EventHistory
        return EventHistory(self._events)

    @property
    def run_metadata(self):
        """Immutable resource provenance, not event-derived conversation state."""
        return deepcopy(self._run_metadata)

    def record_run_skills(self, run_id, names, *, discovery=None, deploy=None, environment=None, native_tools=None):
        if not isinstance(names, list) or any(not isinstance(n, str) or not n.strip() for n in names):
            raise ValueError('Skill names must be a list of nonempty strings')
        data = {'available_skills': sorted(set(names))}
        if deploy is not None:
            data['deploy'] = deploy
        if discovery is not None:
            data['discovery'] = discovery
        if environment is not None:
            data['environment'] = environment
        if native_tools is not None:
            data['native_tools'] = native_tools
        self.merge_run_metadata({run_id: data})

    def merge_run_metadata(self, metadata):
        """Add provenance atomically, accepting identical entries on retry."""
        from cota.store.snapshots import digest
        candidate = validate_run_metadata_for_ids(metadata, self._run_ids)
        for run_id, data in candidate.items():
            if run_id in self._run_metadata and digest(self._run_metadata[run_id]) != digest(data):
                raise RunMetadataConflict(run_id)
        changed = not candidate.keys() <= self._run_metadata.keys()
        self._run_metadata.update(candidate)
        return changed

    @property
    def latest_user_event(self):
        return deepcopy(self._latest_user_event)

    @property
    def execution_input(self) -> Optional[Event]:
        """Detached input referenced by run_started, including a late retry."""
        return deepcopy(self._event_map.get(self._execution.get('input_event_id')))

    @property
    def latest_bot_event(self):
        return deepcopy(self._latest_bot_event)

    def reply_metadata(self, source, *, input_event_id=None, **fields):
        """Route a live reply using its triggering input, even when newer inputs are visible."""
        trigger = self._event_map.get(input_event_id or self._execution.get('input_event_id'))
        if trigger is not None and (route := trigger.metadata.get('channel_metadata')):
            fields['channel_metadata'] = deepcopy(route)
        return {'source': source, **fields}

    def send_message_chat_id(self, event_id):
        """Return a destination only for a reply linked to its send_message call."""
        from cota.inputs import is_scheduled_session
        reply = self._event_map.get(event_id)
        if (reply is None or reply.type != EventType.BOT_UTTER or reply.metadata.get('source') != 'tool'
                or 'send_target' not in reply.metadata or is_scheduled_session(self.session_id)):
            return None
        owner = self._event_map.get(reply.payload.get('tool_event_id'))
        if (owner is None or owner.type != EventType.TOOL_STARTED or owner.tool != 'send_message'
                or owner.run_id != reply.run_id):
            return None
        target = reply.metadata['send_target']
        if not isinstance(target, dict) or set(target) != {'chat_id'}:
            raise ValueError('send_target must contain only chat_id')
        chat_id = target['chat_id']
        if not isinstance(chat_id, str) or not chat_id.strip() or len(chat_id) > 255:
            raise ValueError('send_target.chat_id must be a nonempty string of at most 255 characters')
        return chat_id

    @property
    def created_at(self):
        return self._created_at

    @property
    def updated_at(self):
        return self._updated_at

    @property
    def user_id(self):
        return self._user_id

    @user_id.setter
    def user_id(self, value):
        if value != self._user_id:
            self.update_user(value, {})

    @property
    def active_skill(self):
        return self._active_skill

    @property
    def execution(self):
        return deepcopy(self._execution)

    @property
    def context_messages(self):
        """Derived conversation context; current request instructions are not persisted here."""
        return deepcopy(self._context_messages)

    def append_event(self, event: Event) -> None:
        """Complete live-event metadata, then use exactly the replay reducer."""
        if event.type != EventType.USER_UTTER and event.run_id is None:
            event.run_id = self._execution.get('run_id')
        self.apply_event(event)

    def _validate_transition(self, event):
        current = self._execution.get('run_id')
        status = self._execution.get('status')
        if event.type == EventType.RUN_STARTED:
            if not event.run_id or event.run_id in self._run_ids:
                raise ValueError('run_started requires a new, nonempty run_id')
            if status == 'running':
                raise ValueError('Current execution is still running')
        elif event.type == EventType.RUN_FINISHED and event.run_id == current:
            correction = event.payload['status'] in ('failed', 'interrupted') and event.payload.get('error_type')
            if status not in (None, 'running') and not correction:
                raise ValueError('Current run is already finished')

    def apply_event(self, event: Event) -> None:
        """Apply one fact, in sequence, without I/O or emitting more events.

        Both live execution and replay enter here. Event.timestamp is retained;
        replay never reads the wall clock, calls tools or refreshes user memory.
        """
        self._check_state()
        event.validate()
        if event.event_id in self._event_ids:
            raise ValueError(f'duplicate event_id: {event.event_id}')
        expected = len(self._events) + 1
        if event.sequence not in (None, 0, expected):
            raise ValueError(f'Expected event sequence {expected}')
        from cota.trace import validate_event_references
        validate_event_references(event, self._events, event_map=self._event_map)
        self._validate_transition(event)
        event.sequence = expected
        fact = event._frozen_copy()
        p, kind = fact.payload, fact.type
        current_run = self._execution.get('run_id')
        # Late/foreign run observations are facts for Trace, never commands to
        # the currently executing run. Unbound observations are also trace-only.
        projects_execution = current_run is not None and fact.run_id == current_run
        running = self._execution.get('status') in (None, 'running')
        projects_tool = projects_execution and running
        from cota.events.utils.context import apply_context
        trigger_event = self._event_map.get(p.get('input_event_id')) if kind == EventType.RUN_STARTED else None
        deferred_ids = set()
        if kind == EventType.RUN_STARTED and (p.get('mode') == 'group' or p.get('context_input_id')):
            cutoff_id = p.get('context_input_id', p['input_event_id'])
            cutoff = self._event_map[cutoff_id].sequence
            deferred_ids = {e.event_id for e in self._events
                            if e.type == EventType.USER_UTTER and e.sequence > cutoff}
        context = apply_context(self._context_messages, fact, active_run=current_run if running else None,
                                trigger_event=trigger_event, deferred_input_ids=deferred_ids)
        if kind == EventType.USER_CONTEXT_UPDATED:
            self._user_id = p['user_id']
            self._user_context = deepcopy(p['context'])
        elif kind == EventType.RUN_STARTED:
            self._execution = {
                'engine': p.get('engine', 'pi'), 'engine_version': p.get('engine_version'),
                'run_id': fact.run_id, 'status': 'running',
                'input_event_id': p.get('input_event_id'),
                **({key: p[key] for key in ('mode', 'reason', 'context_through', 'context_input_id') if key in p}),
                'pending_tools': {},
            }
        elif kind == EventType.RUN_FINISHED and projects_execution:
            self._execution['status'] = p['status']
            for key in ('error_type',):
                if key in p:
                    self._execution[key] = deepcopy(p[key])
        elif kind == EventType.TOOL_STARTED and projects_tool:
            self._execution.setdefault('pending_tools', {})[p['tool_call_id']] = {
                'name': p['tool'], 'arguments': deepcopy(p['arguments'])}
        elif kind == EventType.TOOL_RESULT and projects_tool:
            self._execution.setdefault('pending_tools', {}).pop(p['tool_call_id'], None)
            from cota.events.utils.resources import skill_read_name
            skill = skill_read_name(fact)
            if skill:
                self._active_skill = skill
        elif kind == EventType.USER_UTTER:
            self._latest_user_event = fact
        elif kind == EventType.BOT_UTTER:
            self._latest_bot_event = fact
        self._context_messages = freeze_json(context)
        self._events += (fact,)
        self._event_ids.add(fact.event_id)
        self._event_map[fact.event_id] = fact
        if kind == EventType.RUN_STARTED:
            self._run_ids.add(fact.run_id)
        self._hash_fact(fact)
        if self._created_at is None:
            self._created_at = fact.timestamp
        self._updated_at = fact.timestamp
        self._seal_state()

    def _hash_fact(self, event):
        if len(self._event_hashes) > 1:
            self._event_hasher.update(b',')
        self._event_hasher.update(json.dumps(event.as_dict(), sort_keys=True, ensure_ascii=False,
                                            allow_nan=False, separators=(',', ':')).encode())
        self._event_hashes.append(self._event_hasher.copy())

    def event_hash(self, sequence=None):
        """Digest of an already validated immutable prefix; no history scan."""
        sequence = len(self._events) if sequence is None else sequence
        if type(sequence) is not int or not 0 <= sequence < len(self._event_hashes):
            raise ValueError('Cannot edit or delete persisted event facts')
        hasher = self._event_hashes[sequence].copy()
        hasher.update(b']')
        return hasher.hexdigest()

    def _seal_state(self):
        from cota.store.snapshots import digest
        self._state_seal = digest(self._state_values(context=False))
        self._context_seal = self._context_messages
        self._history_seal = self._events

    def _check_state(self):
        from cota.store.snapshots import digest
        if (self._state_seal != digest(self._state_values(context=False))
                or self._context_seal is not self._context_messages
                or self._history_seal is not self._events):
            raise ValueError('DST state must be produced by events; use state mutation APIs')

    def execution_checkpoint(self):
        """Capture a detached branch before Store waits for its session lock."""
        self._check_state()
        return self.events, self.event_hash(), self.run_metadata

    def mark_persisted(self, *, revision, sequence, snapshot_sequence=None):
        """Acknowledge only the prefix written or loaded by Store."""
        if not 0 <= sequence <= len(self._events):
            raise ValueError('Invalid persisted event sequence')
        if snapshot_sequence is not None:
            if not 0 <= snapshot_sequence <= sequence:
                raise ValueError('Invalid snapshot sequence')
            self._snapshot_sequence = snapshot_sequence
        self.revision = revision
        self._persisted_sequence = sequence

    def commit_data(self):
        """Runtime write set. Full validation/export belongs to as_dict/load.

        Public state/history getters are detached. Only apply_event may change
        the private reducer projection; its old image payloads need no second
        validation at the persistence boundary.
        """
        self._check_state()
        metadata = validate_run_metadata_for_ids(self._run_metadata, self._run_ids)
        start = self._persisted_sequence
        return {'session_id': self.session_id, 'revision': self.revision,
                'base_sequence': start, 'last_sequence': len(self._events),
                'events_hash': self.event_hash(), 'prefix_hashes': self._event_hashes,
                'user_id': self._user_id, 'run_metadata': metadata,
                'events': [e.as_dict() for e in self._events[start:]],
                'snapshot_sequence': self._snapshot_sequence}

    def trace(self, run_id: str) -> Dict[str, Any]:
        from cota.trace import build_trace
        return build_trace(self._events, run_id)

    def latest_user_text(self) -> str:
        if self._latest_user_event:
            return self._latest_user_event.text
        return ""

    def latest_bot_text(self) -> str:
        if self._latest_bot_event:
            return self._latest_bot_event.text
        return ""

    # ------------------------------------------------------------------
    # User context (from UserMemory)
    # ------------------------------------------------------------------

    def update_user(self, user_id, context) -> None:
        """Atomically replace identity and its memory; unchanged pairs emit nothing."""
        from cota.executor.user_memory import RESERVED_MEMORY_KEYS
        if isinstance(context, dict):
            context = {key: value for key, value in context.items() if key not in RESERVED_MEMORY_KEYS}
        event = Event(EventType.USER_CONTEXT_UPDATED, {'user_id': user_id, 'context': context})
        previous = {'user_id': self._user_id, 'context': self._user_context}
        if json.dumps(event.payload, sort_keys=True, allow_nan=False) != json.dumps(previous, sort_keys=True, allow_nan=False):
            self.append_event(event)

    def load_user_context(self, user_memory: "UserMemory", *, user_id=_UNSET) -> None:
        """Refresh before new input, recording identity and memory in one fact.

        A failed refresh keeps only this user's previous memory. Switching users
        never inherits the old user's preferences, including when memory is offline.
        """
        target = self.user_id if user_id is _UNSET else user_id
        context = self.user_context if target == self.user_id else {}
        if target and user_memory is not None:
            try:
                loaded = user_memory.get_all(target)
                # Validate the complete pair before replacing the previous context.
                Event(EventType.USER_CONTEXT_UPDATED, {'user_id': target, 'context': loaded})
                context = loaded
            except Exception as error:
                logger.warning('Failed to load user context for %s (%s)', target, type(error).__name__)
        self.update_user(target, context)

    @property
    def user_context(self) -> Dict[str, Any]:
        return deepcopy(self._user_context)

    def get_user_pref(self, key: str, default: Any = None) -> Any:
        return deepcopy(self._user_context.get(key, default))

    # ------------------------------------------------------------------
    # Serialization — events are stored as-is (no compression)
    # ------------------------------------------------------------------

    STATE_VERSION = 11

    def _state_values(self, *, context=True):
        return {
            'user_id': self._user_id, 'user_context': self._user_context,
            'active_skill': self._active_skill,
            'execution': self._execution,
            **({'context_messages': self._context_messages} if context else {}),
            'created_at': self._created_at, 'updated_at': self._updated_at,
            'latest_user_event_id': self._latest_user_event.event_id if self._latest_user_event else None,
            'latest_bot_event_id': self._latest_bot_event.event_id if self._latest_bot_event else None,
        }

    def state_dict(self):
        """Only deterministic state: no history, agent or database revision."""
        return deepcopy(self._state_values())

    @staticmethod
    def _facts(events):
        from cota.trace import validate_event_references
        facts, identities = [], set()
        for index, raw in enumerate(events, 1):
            event = Event.from_dict(raw.as_dict() if isinstance(raw, Event) else raw)
            if event.event_id in identities:
                raise ValueError('duplicate event_id in persisted history')
            if type(event.sequence) is not int or event.sequence != index:
                raise ValueError('Invalid event sequence in persisted history')
            validate_event_references(event, facts)
            identities.add(event.event_id)
            facts.append(event)
        return facts

    def as_dict(self) -> Dict[Text, Any]:
        metadata = validate_run_metadata(self._run_metadata, self._events)
        facts = self._facts(self._events)
        state = self.state_dict()
        # Full detached export for existing history/trace consumers; Store does
        # not persist this document. Physical snapshots contain state_dict only.
        result = {'session_id': self.session_id,
                  'run_metadata': metadata,
                  'revision': self.revision, 'events': [e.as_dict() for e in facts],
                  **state}
        return result

    @classmethod
    def from_events(cls, session_id, events, agent=None, *, snapshot=None, revision=0, run_metadata=None):
        metadata = validate_run_metadata(run_metadata if run_metadata is not None else {}, events)
        facts = cls._facts(events)
        tracker = cls(session_id, agent)
        tracker._run_metadata = metadata
        start = 0
        if snapshot is not None:
            from cota.store.snapshots import usable_snapshot
            if usable_snapshot(snapshot, session_id, facts):
                start = snapshot['last_sequence']
                tracker._snapshot_sequence = start
                state = deepcopy(snapshot['state'])
                tracker._events = tuple(fact.freeze() for fact in facts[:start])
                tracker._run_ids = {fact.run_id for fact in facts[:start] if fact.type == EventType.RUN_STARTED}
                tracker._event_ids = {fact.event_id for fact in tracker._events}
                tracker._event_map = {fact.event_id: fact for fact in tracker._events}
                for name in ('user_id', 'user_context', 'active_skill', 'execution', 'context_messages'):
                    setattr(tracker, '_' + name, state[name])
                tracker._context_messages = freeze_json(tracker._context_messages)
                tracker._created_at, tracker._updated_at = state['created_at'], state['updated_at']
                tracker._latest_user_event = tracker._event_map.get(state['latest_user_event_id'])
                tracker._latest_bot_event = tracker._event_map.get(state['latest_bot_event_id'])
                for fact in facts[:start]:
                    tracker._hash_fact(fact)
                tracker._seal_state()
        for event in facts[start:]:
            tracker.apply_event(event)
        tracker.revision = revision
        return tracker

    @staticmethod
    def _user_content(event):
        from cota.events.utils.context import user_content
        return user_content(event) if event.type == EventType.USER_UTTER else event.text

    def build_history_messages(self) -> List[Dict[str, Any]]:
        """Return business messages, excluding the last user query.

        Full tool history belongs to ``context_messages``. Skill reads and
        tool audit events must not synthesize assistant responses here.
        """
        last_user_idx = next(
            (i for i in range(len(self._events) - 1, -1, -1)
             if self._events[i].type == EventType.USER_UTTER),
            -1,
        )
        messages: List[Dict[str, Any]] = []
        for idx, event in enumerate(self._events):
            if event.type == EventType.USER_UTTER and idx != last_user_idx:
                messages.append({"role": "user", "content": self._user_content(event)})
            elif event.type == EventType.BOT_UTTER:
                messages.append({"role": "assistant", "content": self._user_content(event)})
        return messages

    def extract_messages(self) -> List[Dict[Text, Any]]:
        """Extract user/bot messages for LLM context (e.g. RAG, knowledge)."""
        messages = []
        for e in self._events:
            if e.type == EventType.USER_UTTER:
                messages.append({"role": "user", "content": self._user_content(e)})
            elif e.type == EventType.BOT_UTTER:
                messages.append({"role": "assistant", "content": e.text})
        return messages

    # ------------------------------------------------------------------
    # Prompt formatting
    # ------------------------------------------------------------------

    def format_prompt(self, prompt: Text, append: Optional[Dict] = None) -> Text:
        if append:
            for key, value in append.items():
                prompt = prompt.replace("{{" + key + "}}", value)

        variable_names = re.findall(r"\{\{(\w+)\}\}", prompt)
        format_dict = {
            var_name: self.observe(var_name)
            for var_name in variable_names
        }
        for key in format_dict:
            prompt = prompt.replace("{{" + key + "}}", format_dict[key])
        return prompt


    # ------------------------------------------------------------------
    # Observe methods (for prompt template variables)
    # ------------------------------------------------------------------

    _ALLOWED_OBSERVE_METHODS = {
        "task_description",
        "agent_description",
        "user_context_text",
        "session_summary",
        "latest_user_query",
        "compressed_history",
        "history_messages",
    }

    def observe(self, name):
        if name not in self._ALLOWED_OBSERVE_METHODS:
            logger.warning(
                f"Prompt variable '{{{{{name}}}}}' is not recognized; "
                f"returning empty string. Migrate your prompt template."
            )
            return ""
        method = getattr(self, name)
        return method()

    def task_description(self):
        return self.agent.description or ""

    def agent_description(self):
        return self.agent.description or ""

    def latest_user_query(self):
        return self.latest_user_text()

    def user_context_text(self) -> str:
        from cota.executor.user_memory import RESERVED_MEMORY_KEYS
        if not self._user_context:
            return ""
        lines = []
        for k, v in self._user_context.items():
            if k in RESERVED_MEMORY_KEYS:
                continue
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            lines.append(f"- {k}: {v}")
        return "\n".join(lines)

    def session_summary(self) -> str:
        parts = []
        if self.user_id:
            parts.append(f"user: {self.user_id}")
        parts.append(f"messages: {sum(e.type in (EventType.USER_UTTER, EventType.BOT_UTTER) for e in self._events)}")
        return " | ".join(parts)

    def compressed_history(self) -> str:
        """Format user and bot history without synthesizing tool responses."""
        return "\n".join(
            f"{'user' if event.type == EventType.USER_UTTER else 'bot'}: {event.text}"
            for event in self._events
            if event.type in (EventType.USER_UTTER, EventType.BOT_UTTER)
        )

    def history_messages(self) -> str:
        """Format business-message history for prompt templates."""
        return self.compressed_history()
