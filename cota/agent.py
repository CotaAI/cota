"""Agent owns Bot runtime resources. BotDefinition resolves configuration offline."""
import asyncio
from contextlib import ExitStack
from functools import cached_property
import logging
import os
from pathlib import Path
from typing import Text, Optional, Dict

from cota.bot_loader import BotDefinition
from cota.config import resolve_agent_config, validate_runtime_selection
from cota.endpoints import IMAGE_ENDPOINTS
from cota.executor.environment import DEFAULT_DEPLOY, ExecutionEnvironment
from cota.executor.tools import ToolRegistry
from cota.executor.user_memory import create_user_memory
from cota.llm import LLM
from cota.processor import Processor
from cota.retrieval.embedding import EmbeddingClient
from cota.store import Store

logger = logging.getLogger(__name__)


class Agent:
    def __init__(
        self,
        name: Optional[Text] = None,
        description: Optional[Text] = None,
        llms: Optional[Dict[Text, LLM]] = None,
        store: Optional[Store] = None,
        dialogue: Optional[Dict] = None,
        user_proxy: Optional[Dict] = None,
        environment: Optional[ExecutionEnvironment] = None,
        deploy: str = DEFAULT_DEPLOY,
        file_storage=None,
    ) -> None:
        self.name = name
        self.description = description
        self.skill_paths = []
        self.llms = llms
        self.store = store
        self.dialogue = dialogue or {}
        validate_runtime_selection(self.dialogue)
        self.user_proxy = user_proxy
        self.deploy = deploy
        self.environment = environment if environment is not None else ExecutionEnvironment.for_deployment(
            deploy, {}, base_path=os.getcwd())
        if not isinstance(self.environment, ExecutionEnvironment):
            raise TypeError('environment must be an ExecutionEnvironment')
        self.channel_config = {}
        self._image_endpoints = {}
        self._owned = ExitStack()
        self._lifecycle = asyncio.Lock()
        self._async_setup_done = False
        self._closed = False

        self.config_path: Optional[Text] = None
        self.workspace_path: Optional[Text] = None

        self.user_memory = None
        self._application_owner = None
        self.scheduler_enabled = False
        self.scheduler = None  # Attached only while the owning Application is serving.
        self._tool_registry: Optional[ToolRegistry] = None
        self._files = file_storage
        self._embedding_clients: Dict[str, EmbeddingClient] = {}
        self.knowledge = None
        self._policy_index = None

    @property
    def files(self):
        from cota.files import FileStorage
        if self._files is None:
            if not self.config_path:
                raise ValueError('Set Agent.config_path before using file storage')
            self._files = FileStorage(os.path.join(self.config_path, '.cota', 'files'))
        return self._files

    @classmethod
    def load_from_path(
        cls,
        path: Text,
        store: Optional[Store] = None,
        *,
        delegate_of: Optional[Text] = None,
    ) -> "Agent":
        bot = BotDefinition.load(path, delegate_of=delegate_of)
        system = bot.config['system']
        agent = cls(name=system.get('name'), description=system['description'],
                    store=store, llms={}, dialogue=bot.config['dialogue'], user_proxy=bot.config['user_proxy'],
                    deploy=bot.deploy, environment=bot.environment)
        agent.config_path = str(bot.root)
        agent.workspace_path = str(bot.root / 'workspace')
        agent.skill_paths = [str(bot.root / 'skills')] if (bot.root / 'skills').is_dir() else []
        agent.channel_config = bot.channels
        agent.knowledge = bot.knowledge
        agent._policy_index = bot.policy
        agent._tool_registry = bot.tool_registry(agent)
        agent.scheduler_enabled = delegate_of is None and bot.tools.is_allowed('schedule')
        agent._bind_models(bot.endpoints)
        agent._open_storage(bot.endpoints, delegated=delegate_of is not None)
        return agent

    def _bind_models(self, endpoints):
        for name, settings in endpoints.get('llms', {}).items():
            if name in IMAGE_ENDPOINTS.values():
                self._image_endpoints[name] = settings
            else:
                model = LLM(settings, lazy=True)
                model.name = name
                self.llms[name] = model
        self._embedding_clients = {name: EmbeddingClient(settings)
                                   for name, settings in endpoints.get('embeddings', {}).items()}

    def _open_storage(self, endpoints, *, delegated):
        """Rollback a partial open. An injected Store always belongs to its caller."""
        settings = endpoints['base_store']
        needs_database = not delegated or self.store is None
        with ExitStack() as opened:
            if needs_database and settings.get('dialect', '').startswith('sqlite') and settings['db'] != ':memory:':
                Path(settings['db']).parent.mkdir(parents=True, exist_ok=True)
            if self.store is None:
                self.store = Store.create(settings)
                if hasattr(self.store, 'close'):
                    opened.callback(self.store.close)
            if not delegated:
                self.user_memory = create_user_memory(endpoints)
                if hasattr(self.user_memory, 'close'):
                    opened.callback(self.user_memory.close)
            Path(self.workspace_path).mkdir(parents=True, exist_ok=True)
            self._owned = opened.pop_all()

    @cached_property
    def processor(self):
        """Keep the SDK's default processor lazy. Applications create one per turn."""
        return self.create_processor()

    def get_tool_registry(self) -> ToolRegistry:
        if self._tool_registry is None:
            self._tool_registry = ToolRegistry()
        return self._tool_registry

    def llm_instance(self, llm_name: Optional[Text] = None) -> LLM:
        if not self.llms:
            raise ValueError('No chat model configured; set llms in endpoints.yml')
        if llm_name is None:
            return next(iter(self.llms.values()))
        llm_config = self.llms.get(llm_name)
        if llm_config is None:
            raise ValueError(f"LLM with name '{llm_name}' not found.")
        return llm_config

    def embedding_client(self, name: Optional[Text] = None) -> Optional[EmbeddingClient]:
        if not self._embedding_clients:
            return None
        if name is None:
            return next(iter(self._embedding_clients.values()))
        return self._embedding_clients.get(name)

    async def init_embeddings(self):
        """Attach the optional Policy vector index."""
        index = self._policy_index
        if index is None or index.manifest.embedding is None:
            return
        client = self.embedding_client(index.manifest.embedding)
        if client is None:
            logger.warning('Embedding client %r not found in endpoints', index.manifest.embedding)
            return
        await index.attach_embeddings(client, self.config_path)

    async def async_setup(self):
        """Idempotent async resource initialization. Call once after load_from_path."""
        async with self._lifecycle:
            if self._closed:
                raise RuntimeError('Agent is closed')
            if not self._async_setup_done:
                await self.init_embeddings()
                self._async_setup_done = True

    async def cleanup(self):
        """Close delegated tools first, then clients, then only owned database engines."""
        async with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            with self._owned:
                try:
                    if self._tool_registry is not None:
                        await self._tool_registry.cleanup()
                finally:
                    await self._close_models()

    async def _close_models(self):
        clients = [*(self.llms or {}).values(), *self._embedding_clients.values()]
        unique = {id(client): client for client in clients}
        pending = [client.close() for client in unique.values() if callable(getattr(client, 'close', None))]
        results = await asyncio.gather(*pending, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    def create_processor(self, message_bus=None) -> Processor:
        return Processor(agent=self, store=self.store, message_bus=message_bus)

    @classmethod
    def merge_agent_config(cls, config):
        merged, _, _ = resolve_agent_config(config)
        return merged
