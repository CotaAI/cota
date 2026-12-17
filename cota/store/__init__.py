"""Append-only event persistence with disposable state snapshots.

SQL revisions protect concurrent writers; they do not provide distributed leases
or exactly-once external effects. Runtime still reconciles interrupted tools.
"""
from .base import Store, event_header
from .errors import ExecutionSuperseded, StoreConflict
from .memory import MemoryStore
from .sql import SQLStore

__all__ = ['Store', 'MemoryStore', 'SQLStore', 'StoreConflict', 'ExecutionSuperseded', 'event_header']
