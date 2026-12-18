"""Read a committed prefix once per live notification, keeping cursors per peer."""
import asyncio
import logging

logger = logging.getLogger(__name__)


def _page_cursor(page, after, target):
    cursor = page.get('cursor', target)
    valid = after < cursor < target if page['has_more'] else after <= cursor == target
    if not valid:
        raise RuntimeError('Incomplete committed Web history')
    return cursor


async def committed_pages(application, session_id, after, target):
    # A higher sequence can be published before an earlier commit's callback.
    # Use the event cursor even for pages containing no public utterances.
    while after < target:
        page = await asyncio.wait_for(application.history(
            session_id, after=after, until=target, limit=500), 10)
        cursor = _page_cursor(page, after, target)
        yield cursor, page['messages']
        after = cursor


async def broadcast(service, session_id, group, frame, disconnect):
    """Called under the session publication lock. Never wait on a subscriber."""
    live = set()
    for peer in tuple(group):
        try:
            if peer.replaying and peer.replay_session == session_id:
                peer.pending.put_nowait(frame)
            elif frame.get('type') != 'message' or session_id not in peer.cursors:
                peer.enqueue(frame)
            elif peer.cursors[session_id] < frame['sequence']:
                live.add(peer)
        except asyncio.QueueFull:
            disconnect(peer)
    if not live:
        return

    # The projection is identical for the room. Each writer still checks its
    # own credentials and access immediately before sending every frame.
    after = min(peer.cursors[session_id] for peer in live)
    try:
        async for cursor, messages in committed_pages(service.application, session_id, after, frame['sequence']):
            live.intersection_update(group)
            if not live:
                return
            for peer in tuple(live):
                previous = peer.cursors[session_id]
                if previous >= cursor:
                    continue
                try:
                    for message in messages:
                        if message['sequence'] > previous:
                            peer.enqueue(message)
                    peer.cursors[session_id] = cursor
                except asyncio.QueueFull:
                    live.remove(peer)
                    disconnect(peer)
            if not live:
                return
    except Exception:
        logger.exception('Cannot read committed Web messages')
        for peer in live.intersection(group):
            disconnect(peer)


async def replay(service, peer, session_id, after, recent):
    """Register first, replay a fixed snapshot, then drain racing notifications."""
    page = (await service.message_page(peer.user_id, session_id, limit=50) if recent else
            await service.history(peer.user_id, session_id, after=after, limit=500))
    through = page['through']
    while True:
        if not recent:
            after = _page_cursor(page, after, through)
        for message in page['messages']:
            await peer.enqueue_replay(message)
        if recent or not page['has_more']:
            break
        page = await service.history(peer.user_id, session_id, after=after, limit=500, until=through)
    peer.cursors[session_id] = through
    await peer.enqueue_replay({'type': 'ready', 'session_id': session_id, 'cursor': through,
                               **({'has_more': page['has_more']} if recent else {})})
    while not peer.pending.empty():
        frame = peer.pending.get_nowait()
        if frame.get('type') != 'message':
            await peer.enqueue_replay(frame)
            continue
        async for cursor, messages in committed_pages(
                service.application, session_id, peer.cursors[session_id], frame['sequence']):
            for message in messages:
                await peer.enqueue_replay(message)
            peer.cursors[session_id] = cursor
