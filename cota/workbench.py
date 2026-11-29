"""Read models shared by the built-in workbench, management HTTP API and CLI."""
from pathlib import Path

import yaml

from cota.annotation_files import dialogue_worksheet
from cota.conversation import message_record
from cota.store import Store


def open_bot_store(config):
    """Attach to an existing Bot database without starting the Bot or running DDL."""
    path = Path(config).resolve()
    with (path / 'endpoints.yml').open(encoding='utf-8') as file:
        settings = dict((yaml.safe_load(file) or {}).get('base_store', {}))
    if settings.get('type', 'memory').lower() != 'sql':
        raise ValueError('独立命令需要持久化 SQL Store。内存会话请用 cota shell/run --workbench。')
    if settings.get('dialect', 'mysql+pymysql').startswith('sqlite'):
        database = settings.get('db', 'cota.db')
        if database == ':memory:':
            raise ValueError('独立命令不能读取 SQLite 内存库，请在 Bot 进程内打开工作台。')
        settings['db'] = str((path / database).resolve())
        if not Path(settings['db']).is_file():
            raise ValueError(f'会话数据库不存在：{settings["db"]}')
    return Store.create(settings, existing_only=True)


async def dialogue_page(store, session_id, *, before=None, after=None, limit=50):
    """Newest page by default, returned in reading order. Cursors are exclusive."""
    if (after is not None and before is not None) or not 1 <= limit <= 100:
        raise ValueError('Use before or after, and 1 <= limit <= 100')
    newest_first = after is None
    rows = await store.utterances(session_id, after=after if after is not None else 0, before=before,
                                  latest=newest_first, limit=limit + 1)
    page = rows[:limit]
    if newest_first:
        page.reverse()
    messages = [{**message_record(session_id, e), 'run_id': e['run_id']} for e in page]
    return {'messages': messages, 'has_more': len(rows) > limit}


async def policy_draft(store, session_id, run_ids=()):
    """Take a committed boundary; selected runs are paired to their actual triggering input."""
    if len(run_ids) > 30 or len(set(run_ids)) != len(run_ids) or any(not r or len(r) > 255 for r in run_ids):
        raise ValueError('选择 1–30 个不重复的运行 ID，或不指定以导出整段对话')
    metadata = await store.session_metadata(session_id)
    if metadata is None:
        raise LookupError('会话不存在')
    through = metadata['last_sequence']
    messages = []

    def add(event):
        # Keep only author-visible content; original facts stay in Store.
        payload = event['payload']
        messages.append((event['type'], {k: payload[k] for k in ('text', 'metadata', 'attachments') if k in payload}))

    async def collect(run_id=None):
        cursor = 0
        while cursor < through:
            rows = await store.utterances(session_id, run_id=run_id, after=cursor, before=through + 1)
            for row in rows:
                if run_id is None or row['type'] == 'bot_utter':
                    add(row)
            if len(rows) < 100:
                break
            cursor = rows[-1]['sequence']

    starts = []
    for run_id in run_ids:
        start = await store.run_start(session_id, run_id)
        if not start or start['sequence'] > through:
            raise LookupError('找不到该会话中的运行')
        starts.append(start)
    if starts:
        starts.sort(key=lambda e: e['sequence'])
        for start in starts:
            input_id = start['summary'].get('input_event_id')
            if input_id:
                user = await store.event_by_id(session_id, input_id)
                if not user or user['type'] != 'user_utter':
                    raise ValueError('找不到本轮关联的用户消息')
                add(user)
            await collect(start['run_id'])
    else:
        await collect()
    if not messages:
        raise ValueError('会话没有可标注的对话')
    source = {'session_id': session_id, 'through_sequence': through}
    if starts:
        source['run_ids'] = [s['run_id'] for s in starts]
    return dialogue_worksheet(session_id, messages), source
