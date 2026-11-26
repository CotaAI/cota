"""Read-only Markdown sources. Search scans the current files on demand."""
from dataclasses import dataclass
import json
import os
from pathlib import Path

from cota.retrieval.chunker import parse_frontmatter

_MAX_FILE_BYTES = 1024 * 1024
_MAX_SCAN_BYTES = 8 * 1024 * 1024
_MAX_SCAN_ENTRIES = 2000
_PAGE_CHARS = 6000
_TEXT_SUFFIXES = {'.md', '.txt'}


def _relative(value):
    if not isinstance(value, str) or not value.strip() or '\\' in value or '\0' in value:
        raise ValueError('Use a knowledge-relative path')
    path = Path(value)
    if path.is_absolute() or any(piece.startswith('.') for piece in path.parts):
        raise ValueError('Use a knowledge-relative path without hidden components or traversal')
    return path


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise TimeoutError('Knowledge file operation cancelled')


@dataclass(frozen=True)
class KnowledgeSource:
    name: str
    description: str
    guidance: str
    root: Path
    include: tuple[Path, ...]

    @classmethod
    def load(cls, bot_path):
        bot = Path(bot_path).resolve()
        manifest = bot / 'knowledge' / 'KNOWLEDGE.md'
        if not manifest.is_file():
            return None
        meta, guidance = parse_frontmatter(manifest.read_text(encoding='utf-8'))
        for key in ('name', 'description'):
            if not isinstance(meta.get(key), str) or not meta[key].strip():
                raise ValueError(f'KNOWLEDGE.md requires {key} in frontmatter')
        unknown = set(meta) - {'name', 'description', 'root', 'include'}
        if unknown:
            raise ValueError(f'Unsupported KNOWLEDGE.md fields: {", ".join(sorted(unknown))}')
        root = meta.get('root', 'knowledge')
        if not isinstance(root, str) or not root.strip():
            raise ValueError('KNOWLEDGE.md root must be a directory path')
        root = (bot / root).resolve(strict=True)
        if not root.is_dir():
            raise ValueError('KNOWLEDGE.md root must be a directory')
        include = meta.get('include', ['.'])
        if not isinstance(include, list) or not include:
            raise ValueError('KNOWLEDGE.md include must list one or more relative paths')
        paths = tuple(dict.fromkeys(_relative(value) for value in include))
        for path in paths:
            resolved = (root / path).resolve(strict=True)
            if resolved != root / path or not (resolved.is_dir() or cls._is_note(resolved)):
                raise ValueError('KNOWLEDGE.md include entries must be local directories or notes')
        return cls(meta['name'].strip(), meta['description'].strip(), guidance.strip()[:3000], root, paths)

    @staticmethod
    def _is_note(path):
        return path.name != 'KNOWLEDGE.md' and path.suffix.lower() in _TEXT_SUFFIXES

    @property
    def catalog(self):
        return {'name': self.name, 'description': self.description}

    def _path(self, relative):
        path = self.root / relative
        if not any(relative.is_relative_to(included) for included in self.include):
            raise ValueError('Path is outside the allowed knowledge scope')
        if path.resolve(strict=True) != path:
            raise ValueError('Symbolic links are outside the knowledge scope')
        return path

    @staticmethod
    def _read_text(path, limit):
        with path.open('rb') as file:
            body = file.read(limit + 1)
        if len(body) > limit:
            return None, len(body)
        return body.decode('utf-8'), len(body)

    def read(self, path, offset=0, *, cancelled=None):
        _check_cancelled(cancelled)
        relative = _relative(path)
        if not relative.suffix:
            relative = relative.with_suffix('.md')
        note = self._path(relative)
        if not self._is_note(note) or not note.is_file():
            raise ValueError('Path must point to a Markdown or text note')
        if type(offset) is not int or offset < 0:
            raise ValueError('Offset must be a nonnegative character offset')
        text, _ = self._read_text(note, _MAX_FILE_BYTES)
        _check_cancelled(cancelled)
        if text is None:
            raise ValueError('Note exceeds the maximum readable size')
        end = offset + _PAGE_CHARS
        return {'path': relative.as_posix(), 'text': text[offset:end],
                **({'next_offset': end} if end < len(text) else {})}

    def _notes(self, cancelled):
        notes, entries = set(), 0
        for scope in self.include:
            _check_cancelled(cancelled)
            try:
                start = self._path(scope)
            except FileNotFoundError:
                continue
            walk = os.walk(start) if start.is_dir() else [(start.parent, [], [start.name])]
            for directory, dirs, names in walk:
                _check_cancelled(cancelled)
                entries += len(dirs) + len(names)
                if entries > _MAX_SCAN_ENTRIES:
                    return notes, True
                dirs[:] = sorted(name for name in dirs if not name.startswith('.')
                                 and not (Path(directory) / name).is_symlink())
                for name in sorted(names):
                    _check_cancelled(cancelled)
                    path = Path(directory) / name
                    if not name.startswith('.') and self._is_note(path) and not path.is_symlink() and path.is_file():
                        notes.add(path.relative_to(self.root))
        return notes, False

    def search(self, query, *, cancelled=None):
        if not isinstance(query, str) or not query.strip() or len(query) > 300:
            raise ValueError('Query must be a nonempty literal keyword or phrase up to 300 characters')
        keyword = query.strip().casefold()
        notes, limited = self._notes(cancelled)
        # Link-heavy vaults often repeat a title. Prefer the actual note over
        # pages that merely mention it, even when the result budget is small.
        def rank(note):
            path = note.as_posix()
            return (note.stem.casefold() != keyword, keyword not in path.casefold(), path)

        hits, remaining = [], _MAX_SCAN_BYTES
        for note in sorted(notes, key=rank):
            _check_cancelled(cancelled)
            try:
                text, size = self._read_text(self._path(note), min(_MAX_FILE_BYTES, remaining))
            except (OSError, ValueError):
                continue
            _check_cancelled(cancelled)
            remaining -= size
            if text is None:
                limited = True
            hit = next(((number, line) for number, line in enumerate((text or '').splitlines(), 1)
                        if keyword in line.casefold()), None)
            path = note.as_posix()
            if hit:
                number, line = hit
                start_column = max(0, line.casefold().index(keyword) - 70)
                hits.append({'path': path, 'line': number, 'excerpt': line[start_column:start_column + 300]})
            elif keyword in path.casefold():
                hits.append({'path': path})
            if remaining <= 0 or len(hits) >= 12:
                return {'matches': hits, 'limited': True}
        return {'matches': hits, 'limited': limited}

    def execute(self, name, args, *, cancelled=None):
        try:
            match name:
                case 'read_note':
                    result = self.read(**args, cancelled=cancelled)
                case 'search_notes':
                    result = self.search(**args, cancelled=cancelled)
                case _:
                    raise ValueError('Unknown knowledge tool')
            text, failed = json.dumps(result, ensure_ascii=False), False
        except ValueError as error:
            text, failed = str(error), True
        except TimeoutError:
            return {'content': [{'type': 'text', 'text': 'Knowledge file operation timed out.'}],
                    'details': {'status': 'timeout'}, 'isError': True}
        except OSError:
            text, failed = 'Knowledge path is missing or unreadable', True
        return {'content': [{'type': 'text', 'text': text}], 'details': {}, 'isError': failed}
