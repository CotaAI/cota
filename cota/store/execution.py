"""Exclusive local execution, interrupted-run recovery and detached checkpoints."""
from contextlib import nullcontext
from copy import deepcopy
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from cota.dst import DST
from cota.events import Event
from cota.run_metadata import RunMetadataConflict

from .delivery import validate_target
from .errors import ExecutionSuperseded, StoreConflict
from .snapshots import digest


class ExecutionMixin:
    """Merge an execution view without overwriting later conversation inputs."""

    def execution_guard(self, session_id):
        """Local exclusion only; remote SQL backends retain conservative recovery."""
        from cota.runtime.execution import local_execution_guard
        if os.name != 'posix':
            return nullcontext(None)
        engine = getattr(self, 'engine', None)
        if engine is not None and engine.dialect.name != 'sqlite':
            return nullcontext(None)
        if self._execution_directory is None:
            self._execution_directory = TemporaryDirectory(prefix='cota-executors-')
        directory = (Path(self._execution_directory.name) if isinstance(self._execution_directory, TemporaryDirectory)
                     else self._execution_directory)
        return local_execution_guard(directory, session_id)

    async def recover_interrupted_run(self, dst):
        """Close a proven exited local run, without resuming or retrying tools.

        Save uses the existing revision check; concurrent conversation changes
        fail rather than replacing newer facts. Reads never call this method.
        """
        if dst.execution.get('status') != 'running':
            return
        from cota.runtime.pi_runtime import RunInProgress
        run_id = dst.execution['run_id']
        start = dst.execution_start
        with self.execution_guard(dst.session_id) as guard:
            if guard is None or start is None or start.payload.get('executor') != guard.identity:
                raise RunInProgress('Previous executor ownership cannot be verified locally; '
                                    'reconcile its executor before submitting new input')
            dst.append_event(Event('run_finished', {'status': 'interrupted', 'error_type': 'ExecutorExited'},
                                   run_id=run_id))
            await self.save(dst)

    async def save_execution(self, dst, delivery_target=None, *, expected_sequence=None, base=None):
        """Merge a detached execution's facts into the latest session journal.

        Later conversation inputs may be absent from ``dst`` by design. Event
        identities, rather than its local sequences or revision, identify facts
        already committed. The runtime view remains unchanged; returned records
        contain canonical sequences for delivery and other external references.
        A caller may hand over its freshly loaded base on the first checkpoint.
        An identical persisted prefix is then excluded from the returned records.
        """
        target = validate_target(delivery_target)
        # The branch can advance while SQL/lock I/O yields. ACK exactly this
        # immutable write boundary, never a later event not included in it.
        branch_events, branch_hash, branch_metadata = dst.execution_checkpoint()
        branch_count = len(branch_events)
        async with self.session_lock(dst.session_id):
            cached = self._execution_commits.get(dst)
            current = await self.session_metadata(dst.session_id)
            count = cached['count'] if cached else 0
            if cached and cached['revision'] == (current or {}).get('revision', 0):
                canonical = cached['canonical']
            elif (not cached and base is not None and current and base is not dst
                  and base.session_id == dst.session_id and base.revision == current['revision']
                  and len(base.events) == current['last_sequence'] and base.event_hash() == current['events_hash']):
                canonical = base
            else:
                canonical = await self.load(dst.session_id, agent=dst.agent)
                if canonical is None:
                    canonical = DST(dst.session_id, dst.agent)
            if expected_sequence is not None and len(canonical.events) != expected_sequence:
                raise ExecutionSuperseded('Conversation changed before optional execution started')
            if not cached and base is not None:
                # A concurrent input may extend the canonical journal. A queued
                # mention may exclude later inputs. Skip only a shared prefix.
                size = len(base.events)
                if (size <= min(branch_count, len(canonical.events))
                        and dst.event_hash(size) == canonical.event_hash(size)):
                    count = size
            if cached and (branch_count < count or dst.event_hash(count) != cached['hash']):
                raise StoreConflict('Cannot edit persisted execution events')
            committed = dict(cached['committed']) if cached else {}
            changed = False
            try:
                for item in branch_events[count:]:
                    event = item.as_dict()
                    previous = canonical.get_event(event['event_id'])
                    if previous is not None:
                        previous = previous.as_dict()
                        if digest({**previous, 'sequence': None}) != digest({**event, 'sequence': None}):
                            raise StoreConflict(f"Cannot edit persisted event: {event['event_id']}")
                    else:
                        fact = Event.from_dict({**event, 'sequence': None})
                        canonical.apply_event(fact)
                        previous = fact.as_dict()
                        changed = True
                    committed[event['event_id']] = previous
                # A detached view may legitimately lack a later run's metadata,
                # but cannot delete metadata it has already committed itself.
                if cached and any(branch_metadata.get(k) != v for k, v in cached['runs'].items()):
                    raise StoreConflict('Cannot edit persisted run metadata')
                try:
                    metadata_changed = canonical.merge_run_metadata(branch_metadata)
                except RunMetadataConflict as error:
                    raise StoreConflict(f'Cannot edit persisted run metadata: {error.run_id}') from error
                if changed or metadata_changed:
                    await self.save(canonical, delivery_target=target)
            except BaseException:
                # A failed transaction may have advanced the private reducer;
                # never reuse it without reloading the committed journal.
                self._execution_commits.pop(dst, None)
                raise
            self._execution_commits[dst] = {
                'revision': canonical.revision, 'canonical': canonical,
                'count': branch_count, 'hash': branch_hash,
                'runs': branch_metadata, 'committed': committed}
            return deepcopy(committed)
