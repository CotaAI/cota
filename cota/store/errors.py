"""Conflicts detected before committing execution facts."""


class StoreConflict(RuntimeError):
    """Reload and reconcile a newer session revision before retrying."""


class ExecutionSuperseded(StoreConflict):
    """Optional execution was approved against a conversation that has changed."""
