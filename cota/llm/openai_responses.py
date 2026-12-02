"""Responses API adapter for Python-side model calls outside the Pi loop."""

from .observation import provider_request, provider_response, provider_transport
from .openai import OpenAIClient


def _input_content(content):
    if not isinstance(content, list):
        return content or ''
    blocks = []
    for block in content:
        if block['type'] == 'image_url':
            image = block['image_url']
            blocks.append({'type': 'input_image', 'image_url': image['url'],
                           'detail': image.get('detail', 'auto')})
        elif block['type'] == 'text':
            blocks.append({'type': 'input_text', 'text': block['text']})
        else:
            blocks.append(block)
    return blocks


def _input_items(messages):
    for message in messages:
        role = message['role']
        content = _input_content(message.get('content'))
        if role == 'tool':
            yield {'type': 'function_call_output', 'call_id': message['tool_call_id'], 'output': content}
            continue
        if content or role != 'assistant':
            yield {'role': 'developer' if role == 'system' else role, 'content': content}
        for call in message.get('tool_calls', []):
            function = call['function']
            yield {'type': 'function_call', 'call_id': call['id'], 'name': function['name'],
                   'arguments': function['arguments']}


class OpenAIResponsesClient(OpenAIClient):
    async def generate_chat(self, messages, max_tokens=500, response_format=None,
                            tools=None, tool_choice=None, temperature=None):
        request = {'model': self.model, 'input': list(_input_items(messages)),
                   'max_output_tokens': max(16, max_tokens), 'store': False}
        if self.reasoning_effort is not None:
            request['reasoning'] = {'effort': self.reasoning_effort}
        if response_format and response_format.get('type') != 'text':
            fmt = ({'type': 'json_schema', **response_format['json_schema']}
                   if response_format['type'] == 'json_schema' else response_format)
            request['text'] = {'format': fmt}
        if tools:
            request['tools'] = [
                {'type': 'function', 'strict': False, **tool['function']} if tool['type'] == 'function' else tool
                for tool in tools]
            if tool_choice:
                request['tool_choice'] = ({'type': 'function', 'name': tool_choice['function']['name']}
                                          if isinstance(tool_choice, dict) else tool_choice)
        if temperature is not None:
            request['temperature'] = temperature
        provider_transport(timeout_seconds=self.timeout_seconds, max_retries=self.max_retries)
        await provider_request(request)
        response = await self.client.responses.create(**request)
        provider_response(response)
        calls = [{'id': item.call_id, 'type': 'function',
                  'function': {'name': item.name, 'arguments': item.arguments}}
                 for item in response.output if item.type == 'function_call']
        if response.status == 'completed':
            finish = 'tool_calls' if calls else 'stop'
        elif response.status == 'incomplete':
            cause = getattr(getattr(response, 'incomplete_details', None), 'reason', None)
            finish = 'length' if cause == 'max_output_tokens' else cause or 'incomplete'
        else:
            raise RuntimeError(f'OpenAI Responses request status: {response.status}')
        result = {'content': response.output_text, 'finish_reason': finish}
        if calls:
            result['tool_calls'] = calls
        if response.usage is not None:
            usage = response.usage
            cached = getattr(usage.input_tokens_details, 'cached_tokens', 0) or 0
            result['usage'] = {'input': max(0, usage.input_tokens - cached), 'output': usage.output_tokens,
                               'cacheRead': cached, 'cacheWrite': 0, 'totalTokens': usage.total_tokens,
                               'cost': {'input': 0, 'output': 0, 'cacheRead': 0, 'cacheWrite': 0, 'total': 0}}
        return result
