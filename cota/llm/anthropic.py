"""Anthropic (Claude) native API adapter.

Receives messages in OpenAI format (system/user/assistant/tool) and converts
them to Anthropic's native Messages API format before sending.
"""

import json
import logging
from typing import Any, Dict, List, Optional, Text

from .base import LLMClient
from .observation import (provider_request, provider_response, provider_transport)
from .limits import DEFAULT_TIMEOUT_SECONDS, DEFAULT_MAX_RETRIES

logger = logging.getLogger(__name__)


def _openai_to_anthropic_messages(messages):
    """Convert OpenAI-format messages to Anthropic format.

    Key differences:
    - system messages → separate system parameter
    - assistant tool_calls → assistant content blocks with type=tool_use
    - tool messages → user content blocks with type=tool_result
    - Anthropic requires alternating user/assistant turns
    """
    system = None
    converted = []

    i = 0
    while i < len(messages):
        msg = messages[i]
        role = msg['role']

        if role == 'system':
            system = msg['content']
            i += 1
            continue

        if role == 'user':
            content = msg.get('content', '')
            if isinstance(content, str):
                converted.append({'role': 'user', 'content': content})
            elif isinstance(content, list):
                blocks = []
                for c in content:
                    if c.get('type') == 'text':
                        blocks.append(c)
                    elif c.get('type') == 'image_url':
                        url = c['image_url']['url']
                        if url.startswith('data:'):
                            media_type, _, b64 = url.partition(';base64,')
                            media_type = media_type.replace('data:', '')
                            blocks.append({
                                'type': 'image',
                                'source': {'type': 'base64', 'media_type': media_type, 'data': b64},
                            })
                        else:
                            blocks.append({'type': 'image', 'source': {'type': 'url', 'url': url}})
                    else:
                        blocks.append({'type': 'text', 'text': str(c)})
                converted.append({'role': 'user', 'content': blocks})
            else:
                converted.append({'role': 'user', 'content': str(content)})
            i += 1
            continue

        if role == 'assistant':
            blocks = []
            text = msg.get('content') or ''
            if text:
                blocks.append({'type': 'text', 'text': text})
            for tc in msg.get('tool_calls', []):
                fn = tc.get('function', {})
                try:
                    args = json.loads(fn.get('arguments', '{}'))
                except (json.JSONDecodeError, TypeError):
                    args = {}
                blocks.append({
                    'type': 'tool_use',
                    'id': tc['id'],
                    'name': fn.get('name', ''),
                    'input': args,
                })
            converted.append({'role': 'assistant', 'content': blocks if blocks else ''})
            i += 1
            continue

        if role == 'tool':
            tool_results = []
            while i < len(messages) and messages[i]['role'] == 'tool':
                t = messages[i]
                tool_results.append({
                    'type': 'tool_result',
                    'tool_use_id': t['tool_call_id'],
                    'content': t.get('content', ''),
                })
                i += 1
            converted.append({'role': 'user', 'content': tool_results})
            continue

        converted.append({'role': 'user', 'content': str(msg.get('content', ''))})
        i += 1

    # Anthropic requires strict user/assistant alternation — merge consecutive same-role turns
    merged = []
    for entry in converted:
        if merged and merged[-1]['role'] == entry['role']:
            prev = merged[-1]['content']
            curr = entry['content']
            if isinstance(prev, str) and isinstance(curr, str):
                merged[-1]['content'] = prev + '\n' + curr
            else:
                if isinstance(prev, str):
                    prev = [{'type': 'text', 'text': prev}] if prev else []
                if isinstance(curr, str):
                    curr = [{'type': 'text', 'text': curr}] if curr else []
                merged[-1]['content'] = prev + curr
        else:
            merged.append(entry)

    return system, merged


class AnthropicClient(LLMClient):
    def __init__(self, api_key: Text, base_url: Text, model: Text,
                 timeout_seconds=DEFAULT_TIMEOUT_SECONDS, max_retries=DEFAULT_MAX_RETRIES):
        from anthropic import AsyncAnthropic
        self.model = model
        self.timeout_seconds, self.max_retries = timeout_seconds, max_retries
        self.client = AsyncAnthropic(
            api_key=api_key, base_url=base_url,
            timeout=timeout_seconds, max_retries=max_retries,
        )

    async def generate_chat(self, messages: List[Dict[Text, Text]], max_tokens: int = 500,
                            response_format: Optional[Dict[Text, Text]] = None,
                            tools: Optional[List[Dict[Text, Any]]] = None,
                            tool_choice: Optional[str] = None,
                            temperature: Optional[float] = None) -> Dict[Text, Any]:
        system, conv = _openai_to_anthropic_messages(messages)

        request: Dict[str, Any] = {'model': self.model, 'messages': conv, 'max_tokens': max_tokens}
        if system:
            request['system'] = system
        if temperature is not None:
            request['temperature'] = temperature

        if tools:
            request['tools'] = [
                {'name': t['function']['name'],
                 'description': t['function'].get('description', ''),
                 'input_schema': t['function'].get('parameters', {'type': 'object', 'properties': {}})}
                for t in tools if t.get('type') == 'function'
            ]
            if tool_choice == 'auto':
                request['tool_choice'] = {'type': 'auto'}
            elif tool_choice == 'required':
                request['tool_choice'] = {'type': 'any'}

        provider_transport(timeout_seconds=self.timeout_seconds, max_retries=self.max_retries)
        await provider_request(request)
        try:
            response = await self.client.messages.create(**request)
        except Exception as e:
            logger.error('Anthropic API error: %s — %s', type(e).__name__, e)
            raise
        provider_response(response)

        result: Dict[str, Any] = {'content': '', 'finish_reason': response.stop_reason}

        text_parts = []
        tool_calls = []
        for block in response.content:
            if block.type == 'text':
                text_parts.append(block.text)
            elif block.type == 'tool_use':
                tool_calls.append({
                    'id': block.id,
                    'type': 'function',
                    'function': {'name': block.name, 'arguments': json.dumps(block.input)},
                })

        result['content'] = '\n'.join(text_parts)
        if tool_calls:
            result['tool_calls'] = tool_calls

        usage = response.usage
        if usage:
            prompt = usage.input_tokens or 0
            output = usage.output_tokens or 0
            cached = getattr(usage, 'cache_read_input_tokens', 0) or 0
            cache_write = getattr(usage, 'cache_creation_input_tokens', 0) or 0
            result['usage'] = {
                'input': max(0, prompt - cached),
                'output': output,
                'cacheRead': cached,
                'cacheWrite': cache_write,
                'totalTokens': prompt + output,
                'cost': {'input': 0, 'output': 0, 'cacheRead': 0, 'cacheWrite': 0, 'total': 0},
            }

        if response.stop_reason == 'max_tokens':
            logger.warning('LLM response truncated at token limit %s', max_tokens)
            result['content'] += '\n\n[WARNING: Response was truncated due to token limit. The output may be incomplete.]'

        return result

    async def close(self):
        await self.client.close()
