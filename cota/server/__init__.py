"""Single-listener Bot application: authorized HTTP API and WebSocket chat.

Public chat exposes conversation messages. Management and diagnostic reads
require explicit application authorization; the local workbench has its own listener.
"""
from .app import create_app

__all__ = ['create_app']
