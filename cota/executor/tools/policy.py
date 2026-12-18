"""Bot-level policy for extension and application tools. Pi native tools use the environment."""
from cota.endpoints import IMAGE_ENDPOINTS

TOOL_GROUPS = {
    'group:network': ['web_fetch'],
    'group:image': list(IMAGE_ENDPOINTS),
    'group:all': [],
}


def _expand_groups(names):
    result = set()
    for name in names:
        if not name.startswith('group:'):
            result.add(name)
        elif name in TOOL_GROUPS:
            result.update(TOOL_GROUPS[name])
        else:
            raise ValueError(f'Unknown tool group: {name}')
    return result


class ToolPolicy:
    """Explicit deny always wins. Scheduling requires an individual opt-in."""

    def __init__(self, allow=None, deny=None):
        # group:all also covers tools registered after policy construction.
        self.allow_all = allow is not None and 'group:all' in allow
        self.deny_all = deny is not None and 'group:all' in deny
        self.allow = _expand_groups(allow) if allow is not None else None
        self.deny = _expand_groups(deny or ())

    def is_allowed(self, tool) -> bool:
        name = tool if isinstance(tool, str) else tool.name
        if self.deny_all or name in self.deny:
            return False
        if name == 'schedule':
            return self.allow is not None and name in self.allow
        return (self.allow is None or self.allow_all or name in self.allow
                or getattr(tool, 'internal', False))

    def send_permissions(self) -> tuple[bool, bool]:
        """Channel options and attachments, honoring legacy file-only policies."""
        full = self.is_allowed('send_message')
        files = ('send_message' not in self.deny and 'send_files' not in self.deny
                 and (full or self.is_allowed('send_files')))
        return full, files
