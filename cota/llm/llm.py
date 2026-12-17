"""Main LLM class for high-level language model operations."""

import asyncio
from functools import cached_property
from typing import List, Dict, Text, Optional, Any

from .factory import LLMClientFactory, validate_chat_options
from .observation import observe_model_call


class LLM:
    """High-level interface for language model operations.
    
    This class provides a unified interface for interacting with various
    language models through different client implementations.
    """
    
    def __init__(self, config: Dict, *, lazy=False):
        """Initialize LLM with configuration.
        
        Args:
            config: Configuration dictionary containing client type and parameters
        """
        self.timeout_seconds, self.max_retries = validate_chat_options(config)
        self.supports_images = config.get('vision', False)
        self.context_window = config.get('context_window')
        self.name = config.get('model')
        if lazy:
            # File-backed Agents have already validated every model, including unused ones.
            self._settings = dict(config)
        else:
            self.client = LLMClientFactory.create_client(config)

    @cached_property
    def client(self):
        if self._settings is None:
            raise RuntimeError('LLM is closed')
        return LLMClientFactory.create_client(self._settings)

    def pi_provider(self):
        """Resolve an ordinary endpoint for Pi; never serialize it into traces.

        Python-specific custom/RAG adapters deliberately retain their own model
        transport. They are not silently treated as compatible streaming APIs.
        """
        from .openai import OpenAIClient
        from .openai_responses import OpenAIResponsesClient
        if type(self.client) not in (OpenAIClient, OpenAIResponsesClient):
            return None
        protocol = {'api': 'openai-responses'} if type(self.client) is OpenAIResponsesClient else {}
        if self.client.reasoning_effort is not None:
            protocol['reasoningEffort'] = self.client.reasoning_effort
        return {'apiKey': self.client.client.api_key, 'baseUrl': str(self.client.client.base_url),
                'model': self.client.model, 'thinking': self.client.thinking,
                'vision': self.supports_images, 'timeoutSeconds': self.timeout_seconds,
                'maxRetries': self.max_retries, **protocol}

    async def generate_chat(
        self, 
        messages: List[Dict[Text, Text]], 
        max_tokens: int = 500,
        response_format: Optional[Dict[Text, Text]] = None,
        tools: Optional[List[Dict[Text, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> Dict[Text, Any]:
        """Generate chat completion using the configured client.
        
        Args:
            messages: List of message dictionaries
            max_tokens: Maximum tokens to generate
            response_format: Response format specification
            tools: Optional list of available tools
            tool_choice: Optional tool choice specification
            
        Returns:
            Dict: Always returns a dictionary with the following structure:
            - "content": str - The generated text content
            - "tool_calls": List[Dict] (optional) - List of tool calls if tools were used
        """
        response_format = response_format or {"type": "text"}
        request = {
            'messages': messages, 'max_tokens': max_tokens,
            'response_format': response_format, 'tools': tools, 'tool_choice': tool_choice,
        }
        if temperature is not None:
            request['temperature'] = temperature
        return await observe_model_call(self._generate_chat, request, llm=self.name)

    async def _generate_chat(self, **request):
        # HTTP read timeouts measure inactivity, not total time. A provider may
        # keep a queued request alive indefinitely with whitespace or heartbeats.
        deadline = asyncio.timeout(self.timeout_seconds)
        try:
            async with deadline:
                return await self.client.generate_chat(**request)
        except TimeoutError:
            if deadline.expired():
                raise TimeoutError(f'Model request exceeded total timeout of {self.timeout_seconds:g} seconds') from None
            raise

    async def close(self):
        self._settings = None
        if 'client' in vars(self):
            await self.client.close()
