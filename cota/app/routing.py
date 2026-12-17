"""Bind replies to the originally admitted conversation and channel account."""
from cota.channels.events import InboundMessage
from cota.inputs import input_event_id
from cota.processor import Processor


def recorded_inbound(event):
    metadata = event['payload']['metadata']
    return InboundMessage(
        channel=metadata.get('channel', 'application'),
        sender_id=metadata['sender_id'], chat_id=metadata.get('chat_id', event['session_id']),
        content=event['payload']['text'], media=metadata.get('media', []),
        metadata=metadata.get('channel_metadata', {}), session_key_override=event['session_id'],
        message_id=metadata['message_id'], conversation_type=metadata.get('mode', 'direct'),
        mentioned=metadata.get('mentioned', False), sender_name=metadata.get('sender_name'),
        reply_to=metadata.get('reply_to'),
        context=event['payload'].get('context'),
        attachments=event['payload'].get('attachments', []))


def input_route(runner, inbound):
    route = {'channel': inbound.channel, 'chat_id': inbound.chat_id}
    channel = runner.get_channel(inbound.channel)
    if getattr(channel, 'durable_delivery', False):
        route['delivery_scope'] = channel.delivery_scope
    return route


async def reply_origin(store, inbound):
    # Redeliveries may change transport fields without changing input identity.
    event = await store.event_by_id(inbound.session_key, input_event_id(inbound.message_id))
    if event is None:
        return inbound, None
    origin = recorded_inbound({**event, 'session_id': inbound.session_key})
    return origin, event['payload']['metadata'].get('delivery_scope')


def _bound_channel(runner, name, scope):
    channel = runner.get_channel(name)
    if scope is not None and getattr(channel, 'delivery_scope', None) != scope:
        return None  # Outbox waits for the original account to be configured.
    return channel


def processor_for(app, inbound, on_input=None, on_reply=None, *, scope=None):
    channel = _bound_channel(app.runner, inbound.channel, scope)
    processor = Processor(app.agent, app.store, app.runner.message_bus, sanitize_errors=True, app_context=app.context,
                          channel_lookup=lambda name: channel if name == inbound.channel else None)
    if getattr(channel, 'supports_streaming', False):
        async def stream(frame):
            # Identity comes from the admitted inbound route, never model data.
            if frame.get('session_id') == inbound.session_key:
                await channel.send_stream(inbound.session_key, frame)
        processor.set_stream_callback(stream)
    if on_reply is None and (scope is not None or getattr(channel, 'durable_delivery', False)):
        processor.set_delivery_target({'channel': inbound.channel,
                                       'scope': scope or channel.delivery_scope,
                                       'chat_id': inbound.chat_id})
    if on_input is not None:
        processor.set_input_callback(on_input)
    if on_reply is not None:
        processor.set_channel_callback(on_reply)
    elif inbound.channel == 'application':
        async def reply_committed(_reply):
            # SDK callers read committed replies through Submission.wait().
            pass
        processor.set_channel_callback(reply_committed)
    return processor


def scheduled_processor(app, route):
    """Run in isolation, with only the scheduler's frozen delivery route."""
    channel = _bound_channel(app.runner, route['channel'], route['scope']) if route else None
    processor = Processor(app.agent, app.store, sanitize_errors=True, app_context=app.context,
                          channel_lookup=lambda name: channel if route and name == route['channel'] else None)
    processor.set_delivery_target(route)
    return processor
