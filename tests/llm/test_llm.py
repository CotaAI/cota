"""Tests for cota.llm — LLM, LLMClientFactory"""

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from cota.llm.llm import LLM
from cota.llm.factory import LLMClientFactory
from cota.llm.openai import OpenAIClient, OpenAIRAGClient
from cota.llm.custom import CustomHttpClient


_BASE_CONFIG = {
    "model": "test-model",
    "type": "openai",
    "key": "sk-test",
    "apibase": "https://api.test.com/v1",
}


class TestLLMClientFactory:

    def test_create_openai_client(self):
        client = LLMClientFactory.create_client(_BASE_CONFIG)
        assert isinstance(client, OpenAIClient)

    def test_create_openai_rag_client(self):
        config = {**_BASE_CONFIG, "type": "openai-rag", "knowledge_id": "k1"}
        client = LLMClientFactory.create_client(config)
        assert isinstance(client, OpenAIRAGClient)

    def test_create_custom_client(self):
        config = {**_BASE_CONFIG, "type": "custom"}
        client = LLMClientFactory.create_client(config)
        assert isinstance(client, CustomHttpClient)

    def test_create_unsupported_raises(self):
        config = {**_BASE_CONFIG, "type": "unsupported"}
        with pytest.raises(ValueError, match="Unsupported"):
            LLMClientFactory.create_client(config)

    def test_missing_key_raises(self):
        config = {"model": "m", "type": "openai", "apibase": "http://x"}
        with pytest.raises(ValueError, match='endpoints.yml'):
            LLMClientFactory.create_client(config)

    def test_default_type_is_openai(self):
        config = {"model": "m", "key": "k", "apibase": "http://x"}
        client = LLMClientFactory.create_client(config)
        assert isinstance(client, OpenAIClient)


class TestLLM:

    def test_init_creates_client(self):
        llm = LLM(_BASE_CONFIG)
        assert llm.client is not None

    @pytest.mark.asyncio
    async def test_chat_completions_accepts_explicit_reasoning_effort(self, monkeypatch):
        llm = LLM({**_BASE_CONFIG, 'model': 'gpt-6.1-terra', 'reasoning_effort': 'none'})
        create = AsyncMock(return_value=SimpleNamespace(choices=[
            SimpleNamespace(finish_reason='stop', message=SimpleNamespace(content='ok', tool_calls=None))
        ]))
        monkeypatch.setattr(llm.client.client.chat.completions, 'create', create)
        try:
            assert llm.pi_provider()['reasoningEffort'] == 'none'
            await llm.generate_chat(messages=[{'role': 'user', 'content': 'Test'}])
        finally:
            await llm.close()
        assert create.await_args.kwargs['reasoning_effort'] == 'none'
        assert 'max_completion_tokens' in create.await_args.kwargs

    @pytest.mark.asyncio
    async def test_responses_endpoint_keeps_auxiliary_calls_on_responses(self, monkeypatch):
        llm = LLM({**_BASE_CONFIG, 'type': 'openai-responses', 'model': 'gpt-6.2-sol',
                   'reasoning_effort': 'low'})
        assert llm.pi_provider()['api'] == 'openai-responses'
        assert llm.pi_provider()['reasoningEffort'] == 'low'
        create = AsyncMock(return_value=SimpleNamespace(
            status='completed', output_text='{}', output=[], usage=None))
        monkeypatch.setattr(llm.client.client.responses, 'create', create)
        try:
            result = await llm.generate_chat(
                messages=[{'role': 'system', 'content': 'Return JSON.'},
                          {'role': 'user', 'content': 'Use this empty object.'}],
                response_format={'type': 'json_object'})
        finally:
            await llm.close()
        assert result['content'] == '{}'
        assert result['finish_reason'] == 'stop'
        request = create.await_args.kwargs
        assert request['input'][0] == {'role': 'developer', 'content': 'Return JSON.'}
        assert request['reasoning'] == {'effort': 'low'}
        assert request['text'] == {'format': {'type': 'json_object'}}
        assert request['store'] is False

    @pytest.mark.asyncio
    async def test_responses_replays_python_tool_calls_with_the_original_id(self, monkeypatch):
        llm = LLM({**_BASE_CONFIG, 'type': 'openai-responses'})
        create = AsyncMock(side_effect=[
            SimpleNamespace(status='completed', output_text='', usage=None, output=[
                SimpleNamespace(type='function_call', call_id='call_probe', name='probe', arguments='{}')]),
            SimpleNamespace(status='completed', output_text='done', usage=None, output=[]),
        ])
        monkeypatch.setattr(llm.client.client.responses, 'create', create)
        tools = [{'type': 'function', 'function': {'name': 'probe', 'parameters': {
            'type': 'object', 'properties': {'text': {'type': 'string'}}}}}]
        user = {'role': 'user', 'content': 'Probe'}
        try:
            result = await llm.generate_chat(messages=[user], tools=tools)
            assert result['finish_reason'] == 'tool_calls'
            result = await llm.generate_chat(messages=[
                user, {'role': 'assistant', 'tool_calls': result['tool_calls']},
                {'role': 'tool', 'tool_call_id': 'call_probe', 'content': 'tool result'},
            ], tools=tools)
        finally:
            await llm.close()
        assert result['content'] == 'done'
        request = create.await_args.kwargs
        assert request['tools'][0]['strict'] is False
        assert request['input'][1:] == [
            {'type': 'function_call', 'call_id': 'call_probe', 'name': 'probe', 'arguments': '{}'},
            {'type': 'function_call_output', 'call_id': 'call_probe', 'output': 'tool result'},
        ]

    @pytest.mark.asyncio
    async def test_generate_chat(self):
        llm = LLM(_BASE_CONFIG)
        llm.client.generate_chat = AsyncMock(
            return_value={"content": "Hello!", "tool_calls": []}
        )
        result = await llm.generate_chat(
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=100,
        )
        assert result["content"] == "Hello!"
        llm.client.generate_chat.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_generate_chat_with_tools(self):
        llm = LLM(_BASE_CONFIG)
        llm.client.generate_chat = AsyncMock(
            return_value={
                "content": "",
                "tool_calls": [{"function": {"name": "exec", "arguments": "{}"}}],
            }
        )
        tools = [{"type": "function", "function": {"name": "exec"}}]
        result = await llm.generate_chat(
            messages=[{"role": "user", "content": "run ls"}],
            tools=tools,
        )
        assert len(result["tool_calls"]) == 1

    @pytest.mark.asyncio
    async def test_generate_chat_default_format(self):
        llm = LLM(_BASE_CONFIG)
        llm.client.generate_chat = AsyncMock(return_value={"content": "ok"})
        await llm.generate_chat(messages=[{"role": "user", "content": "test"}])

        call_args = llm.client.generate_chat.call_args
        assert call_args.kwargs["response_format"] == {"type": "text"}


class TestOpenAIClient:

    def test_init(self):
        client = OpenAIClient(
            api_key="sk-test",
            base_url="https://api.test.com/v1",
            model="gpt-4",
        )
        assert client.model == "gpt-4"

    def test_init_with_thinking(self):
        client = OpenAIClient(
            api_key="sk-test",
            base_url="https://api.test.com/v1",
            model="gpt-4",
            thinking={"budget_tokens": 1000},
        )
        assert client.thinking == {"budget_tokens": 1000}
