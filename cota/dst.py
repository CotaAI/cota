"""Event-derived conversation state for one session.

Live state mutations emit facts and use the same apply_event reducer as replay.
Store persists the facts and caches state snapshots. Agent resources and database
revisions are injected separately; replay never performs external operations.
"""

import json
import re
import logging
from copy import deepcopy
from typing import Text, List, Dict, Any, Optional, TYPE_CHECKING

from cota.config import PROMPT_VARIABLES
from cota.events import Event, EventType
from cota.events.utils.context import apply_context, group_backlog_start, user_content
from cota.events.utils.history import EventHistory, EventJournal, digest, persisted_events
from cota.events.utils.immutable import freeze_json
from cota.events.utils.references import CALL_TYPES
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
        self._events = EventJournal()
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
        self._persisted_sequence = 0
        self._snapshot_sequence = 0
        self._seal_state()
        if user_id is not None:
            self.user_id = user_id

    @property
    def events(self):
        return EventHistory(self._events)

    @property
    def utterances(self):
        """Detached user and bot messages in conversation order, without tool evidence."""
        return EventHistory(self._events.refs.utterances)

    def get_event(self, event_id) -> Optional[Event]:
        return deepcopy(self._events.refs.by_id.get(event_id))

    def tool_event(self, call_id, phase) -> Optional[Event]:
        """Look up one phase of a call in this execution, never a previous run."""
        if phase not in CALL_TYPES:
            raise ValueError('Expected tool_started or tool_result')
        run_id = self._execution.get('run_id')
        if not run_id:
            return None
        return deepcopy(self._events.refs.calls.get((run_id, call_id, phase)))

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
        candidate = validate_run_metadata_for_ids(metadata, self._events.refs.runs)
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
    def execution_start(self) -> Optional[Event]:
        """The start fact of the current run, including its original executor binding."""
        return deepcopy(self._events.refs.runs.get(self._execution.get('run_id')))

    @property
    def execution_input(self) -> Optional[Event]:
        """Detached input referenced by run_started, including a late retry."""
        return self.get_event(self._execution.get('input_event_id'))

    @property
    def latest_bot_event(self):
        return deepcopy(self._latest_bot_event)

    def reply_metadata(self, source, *, input_event_id=None, **fields):
        """Route a live reply using its triggering input, even when newer inputs are visible."""
        trigger = self._events.refs.by_id.get(input_event_id or self._execution.get('input_event_id'))
        if trigger is not None and (route := trigger.metadata.get('channel_metadata')):
            fields['channel_metadata'] = deepcopy(route)
        return {'source': source, **fields}

    def send_message_chat_id(self, event_id):
        """Return a destination only for a reply linked to its send_message call."""
        from cota.inputs import is_scheduled_session
        reply = self._events.refs.by_id.get(event_id)
        if (reply is None or reply.type != EventType.BOT_UTTER or reply.metadata.get('source') != 'tool'
                or 'send_target' not in reply.metadata or is_scheduled_session(self.session_id)):
            return None
        owner = self._events.refs.by_id.get(reply.payload.get('tool_event_id'))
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

    def context_message(self, event_id):
        """Copy only the projected message acknowledged by Pi."""
        for message in reversed(self._context_messages):
            if message['cotaEventId'] == event_id:
                return deepcopy(message)
        raise ValueError(f'No projected message for event {event_id}')

    def deferred_input_ids(self):
        return {m['cotaEventId'] for m in self._context_messages if m.get('cotaDeferred')}

    def group_history_omitted(self, trigger_id, *, max_messages, max_chars):
        """Measure the detached group's backlog, excluding the always-visible trigger."""
        history = [m for m in self._context_messages if m['cotaEventId'] != trigger_id]
        start = group_backlog_start(history)
        for index in range(len(history) - 1, start - 1, -1):
            max_chars -= len(history[index]['content'])
            if max_messages == 0 or max_chars < 0:
                return index - start + 1
            max_messages -= 1
        return 0

    def append_event(self, event: Event) -> None:
        """Complete live-event metadata, then use exactly the replay reducer."""
        if event.type != EventType.USER_UTTER and event.run_id is None:
            event.run_id = self._execution.get('run_id')
        self.apply_event(event)

    def _validate_transition(self, event):
        current = self._execution.get('run_id')
        status = self._execution.get('status')
        if event.type == EventType.RUN_STARTED:
            if not event.run_id or event.run_id in self._events.refs.runs:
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
        fact = self._events.prepare(event)
        self._validate_transition(fact)
        current_run = self._execution.get('run_id')
        active_run = current_run if self._execution.get('status') in (None, 'running') else None
        context = self._project_context(fact, active_run)
        self._events.append(event, prepared=fact)
        self._reduce(fact, active_run)
        self._context_messages = context
        if self._created_at is None:
            self._created_at = fact.timestamp
        self._updated_at = fact.timestamp
        self._seal_state()

    def _project_context(self, fact, active_run):
        """A late retry uses the original input chronology even after compaction."""
        trigger = None
        deferred = set()
        p = fact.payload
        if fact.type == EventType.RUN_STARTED and (p.get('mode') == 'group' or p.get('context_input_id')):
            inputs = self._events.refs.by_id
            trigger = inputs.get(p.get('input_event_id'))
            if trigger is None:
                raise ValueError('Group trigger must reference a user message')
            cutoff = inputs[p.get('context_input_id') or trigger.event_id].sequence
            deferred = {e.event_id for e in self._events[cutoff:] if e.type == EventType.USER_UTTER}
        return freeze_json(apply_context(self._context_messages, fact, active_run=active_run,
                                         trigger_event=trigger, deferred_input_ids=deferred))

    def _reduce(self, fact, active_run):
        """Late tool observations remain trace facts without reopening an execution."""
        p, kind = fact.payload, fact.type
        projects_tool = active_run is not None and fact.run_id == active_run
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
        elif kind == EventType.RUN_FINISHED and fact.run_id and fact.run_id == self._execution.get('run_id'):
            self._execution['status'] = p['status']
            if 'error_type' in p:
                self._execution['error_type'] = p['error_type']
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

    def event_hash(self, sequence=None):
        """Digest of an already validated immutable prefix; no history scan."""
        return self._events.digest(sequence)

    def copy_event_digest(self):
        """Detached incremental hash state for subsequent Store appends."""
        return self._events.copy_digest()

    def _seal_state(self):
        self._state_seal = digest(self._state_values(context=False))
        self._context_seal = self._context_messages
        self._history_seal = self.event_hash()

    def _check_state(self):
        if (self._state_seal != digest(self._state_values(context=False))
                or self._context_seal is not self._context_messages
                or self._history_seal != self.event_hash()):
            raise ValueError('DST state must be produced by events; use state mutation APIs')

    def fork_execution(self):
        """Isolate one turn from later inputs. Store cursors belong to the canonical DST."""
        self._check_state()
        branch = DST(self.session_id, self.agent)
        branch._events = self._events.fork()
        branch.merge_run_metadata(self._run_metadata)
        branch._load_state(self._state_values())
        return branch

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
        metadata = validate_run_metadata_for_ids(self._run_metadata, self._events.refs.runs)
        start = self._persisted_sequence
        return {'session_id': self.session_id, 'revision': self.revision,
                'base_sequence': start, 'last_sequence': len(self._events),
                **self._events.write_set(start),
                'user_id': self._user_id, 'run_metadata': metadata,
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

    def as_dict(self) -> Dict[Text, Any]:
        """Full detached export and audit. Physical snapshots contain only state_dict."""
        return {'session_id': self.session_id, 'revision': self.revision,
                'run_metadata': validate_run_metadata(self._run_metadata, self._events),
                'events': self._events.export(), **self.state_dict()}

    @classmethod
    def from_events(cls, session_id, events, agent=None, *, snapshot=None, revision=0, run_metadata=None):
        tracker = cls(session_id, agent)
        facts = persisted_events(events)
        if snapshot is not None:
            facts = list(facts)
            start = tracker._restore_snapshot(snapshot, facts)
            facts = facts[start:]
        for event in facts:
            tracker.apply_event(event)
        if run_metadata is not None:
            tracker.merge_run_metadata(run_metadata)
        tracker.revision = revision
        return tracker

    def _restore_snapshot(self, snapshot, facts):
        """Rebuild the prefix once. Discard its indexes if the cache is unusable."""
        from cota.store.snapshots import usable_snapshot
        count = snapshot.get('last_sequence') if isinstance(snapshot, dict) else None
        prefix = EventJournal()
        if type(count) is int and 0 < count <= len(facts):
            for event in facts[:count]:
                prefix.append(event)
        if not usable_snapshot(snapshot, self.session_id, prefix):
            return 0
        self._events = prefix
        self._snapshot_sequence = len(prefix)
        self._load_state(snapshot['state'])
        return len(prefix)

    def _load_state(self, state):
        """Restore a validated snapshot or fork from the current frozen projection."""
        self._user_id = state['user_id']
        self._user_context = deepcopy(state['user_context'])
        self._active_skill = state['active_skill']
        self._execution = deepcopy(state['execution'])
        self._context_messages = freeze_json(state['context_messages'])
        self._created_at, self._updated_at = state['created_at'], state['updated_at']
        self._latest_user_event = self._events.refs.by_id.get(state['latest_user_event_id'])
        self._latest_bot_event = self._events.refs.by_id.get(state['latest_bot_event_id'])
        self._seal_state()

    def _business_messages(self, *, exclude=None):
        return [{'role': 'user', 'content': user_content(e)} if e.type == EventType.USER_UTTER
                else {'role': 'assistant', 'content': e.text}
                for e in self._events.refs.utterances if e is not exclude]

    def build_history_messages(self) -> List[Dict[str, Any]]:
        """Business messages excluding the latest user query, even if a reply follows it."""
        return self._business_messages(exclude=self._latest_user_event)

    def extract_messages(self) -> List[Dict[Text, Any]]:
        """All business messages. Tool evidence belongs to context_messages."""
        return self._business_messages()

    def format_prompt(self, prompt: Text, append: Optional[Dict] = None) -> Text:
        if append:
            for key, value in append.items():
                prompt = prompt.replace("{{" + key + "}}", value)

        names = dict.fromkeys(re.findall(r"\{\{(\w+)\}\}", prompt))
        for name in names:
            prompt = prompt.replace("{{" + name + "}}", self.observe(name))
        return prompt

    def observe(self, name):
        if name not in PROMPT_VARIABLES:
            logger.warning(
                f"Prompt variable '{{{{{name}}}}}' is not recognized; "
                f"returning empty string. Migrate your prompt template."
            )
            return ""
        method = getattr(self, name)
        return method()

    def task_description(self):
        return self.agent_description()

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
        parts.append(f"messages: {len(self._events.refs.utterances)}")
        return " | ".join(parts)

    def compressed_history(self) -> str:
        """Format user and bot history without synthesizing tool responses."""
        return "\n".join(
            f"{'user' if event.type == EventType.USER_UTTER else 'bot'}: {event.text}"
            for event in self._events.refs.utterances
        )

    def history_messages(self) -> str:
        """Format business-message history for prompt templates."""
        return self.compressed_history()
