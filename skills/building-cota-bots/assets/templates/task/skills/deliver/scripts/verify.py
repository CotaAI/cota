"""Check one local Markdown artifact without editing it."""
import json
from pathlib import Path
import sys


def verify(path):
    path = Path(path).resolve(strict=True)
    if not path.is_relative_to(Path.cwd().resolve()) or path.suffix.lower() != '.md' or not path.is_file():
        raise ValueError('Expected a Markdown file in the working directory')
    if not path.read_text(encoding='utf-8').strip():
        raise ValueError('Empty document')
    return {'path': str(path), 'bytes': path.stat().st_size}


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('Usage: verify.py FILE.md')
    try:
        print(json.dumps(verify(sys.argv[1]), ensure_ascii=False))
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
