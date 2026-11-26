"""Local notes are scoped and read live without building an index."""
from pathlib import Path

import pytest

from cota.knowledge import KnowledgeSource


@pytest.fixture
def vault(tmp_path):
    bot = tmp_path / 'bot'
    (bot / 'knowledge').mkdir(parents=True)
    root = tmp_path / 'vault'
    (root / 'wiki').mkdir(parents=True)
    (root / 'raw').mkdir()
    (root / 'wiki' / 'overview.md').write_text('# Overview\n[[wiki/refund|细则]]', encoding='utf-8')
    (root / 'wiki' / 'refund.md').write_text('退款期限是七天。', encoding='utf-8')
    (root / 'raw' / 'private.md').write_text('PRIVATE', encoding='utf-8')
    (root / 'wiki' / 'symlink.md').symlink_to(root / 'raw' / 'private.md')
    (root / 'wiki' / '.hidden.md').write_text('PRIVATE', encoding='utf-8')
    (bot / 'knowledge' / 'KNOWLEDGE.md').write_text(
        '---\nname: support\ndescription: refund notes\nroot: ../vault\ninclude: [wiki]\n---\n'
        'Start at wiki/overview.md.', encoding='utf-8')
    return bot, root


def test_live_search_and_path_read(vault):
    bot, root = vault
    source = KnowledgeSource.load(bot)
    assert source.catalog == {'name': 'support', 'description': 'refund notes'}
    assert source.guidance == 'Start at wiki/overview.md.'
    assert source.read('wiki/overview')['path'] == 'wiki/overview.md'
    assert source.search('七天')['matches'][0]['path'] == 'wiki/refund.md'
    note = root / 'wiki' / 'refund.md'
    note.write_text('退款期限是十天。', encoding='utf-8')
    assert source.read('wiki/refund.md')['text'] == '退款期限是十天。'
    assert not source.search('七天')['matches']
    assert source.search('十天')['matches']
    note.unlink()
    assert not source.search('十天')['matches']
    (root / 'wiki' / 'new.md').write_text('十天', encoding='utf-8')
    assert source.search('十天')['matches'][0]['path'] == 'wiki/new.md'


@pytest.mark.parametrize('path', ['raw/private.md', 'wiki/../raw/private.md', 'wiki/symlink.md',
                                  'wiki/.hidden.md', '/etc/passwd'])
def test_read_and_search_respect_scope(vault, path):
    bot, _ = vault
    source = KnowledgeSource.load(bot)
    assert source.execute('read_note', {'path': path})['isError']
    assert not source.search('PRIVATE')['matches']


def test_default_root_and_pagination(tmp_path):
    folder = tmp_path / 'knowledge'
    folder.mkdir()
    (folder / 'KNOWLEDGE.md').write_text('---\nname: local\ndescription: notes\n---\n', encoding='utf-8')
    original = '甲' * 9000 + '乙'
    (folder / 'note.md').write_text(original, encoding='utf-8')
    source = KnowledgeSource.load(tmp_path)
    first = source.read('note.md')
    second = source.read('note.md', first['next_offset'])
    assert first['text'] + second['text'] == original
    assert 'next_offset' not in second
    assert source.execute('read_note', {'path': 'KNOWLEDGE.md'})['isError']


def test_invalid_include_is_rejected(vault):
    bot, _ = vault
    manifest = Path(bot, 'knowledge', 'KNOWLEDGE.md')
    manifest.write_text(manifest.read_text().replace('[wiki]', '[../outside]'), encoding='utf-8')
    with pytest.raises(ValueError, match='traversal'):
        KnowledgeSource.load(bot)


def test_exact_note_title_beats_pages_that_only_link_to_it(vault):
    bot, root = vault
    for index in range(14):
        (root / 'wiki' / f'{index:02d}.md').write_text('See [[wiki/refund|退款细则]]', encoding='utf-8')
    assert KnowledgeSource.load(bot).search('refund')['matches'][0]['path'] == 'wiki/refund.md'
