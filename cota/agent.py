"""Agent — the top-level configuration and resource holder.

Loads agent.yml, initializes LLMs, ToolRegistry, Pi Skill resource paths, Policy,
Knowledge, and Store. Provides a Processor for message handling.
"""

import os
import logging
import asyncio
from typing import Text, Optional, Dict

import yaml

from cota.processor import Processor
from cota.store import Store
from cota.llm import LLM
from cota.config import validate_bot_config
from cota.delegation import DelegatedBotTool, discover_delegates
from cota.knowledge import KnowledgeSource
from cota.policy.index import PolicyIndex
from cota.policy.tool import PolicyTool
from cota.retrieval.embedding import EmbeddingClient

from cota.executor.tools import ToolRegistry
from cota.executor.user_memory import create_user_memory
from cota.constant import DEFAULT_CONFIG
from cota.runtime.pi_runtime import validate_runtime_selection
from cota.executor.environment import DEFAULT_DEPLOY, ExecutionEnvironment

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
        self.processor = Processor(agent=self, store=self.store)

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
        logger.debug(f"Loading agent config from path: {path}")

        with open(os.path.join(path, "agent.yml"), encoding="utf-8") as f:
            agent_config = yaml.safe_load(f)
        with open(os.path.join(path, "endpoints.yml"), encoding="utf-8") as f:
            endpoints_config = yaml.safe_load(f)
        agent_config = cls.merge_agent_config(agent_config)

        system_config = agent_config.get("system", {})
        name = system_config.get("name")
        description = system_config.get("description")
        dialogue = agent_config.get("dialogue", {})
        validate_runtime_selection(dialogue)
        user_proxy = agent_config.get("user_proxy", {})
        deploy = agent_config.get('deploy', DEFAULT_DEPLOY)
        environment = ExecutionEnvironment.for_deployment(deploy, agent_config.get('environment', {}), base_path=path)
        delegates = discover_delegates(path)
        if delegate_of is not None:
            if delegates or dialogue.get('mode', 'direct') != 'direct' or dialogue.get('use_proxy_user'):
                raise ValueError('A delegated Bot must use direct dialogue without proxying or further delegates')
            if delegate_of == 'service' and environment.type != 'none':
                raise ValueError('A service Bot cannot delegate to an unrestricted machine environment')

        # Skill-based business cases
        policy_dir = os.path.join(path, 'policy')
        policy_index = PolicyIndex.build(policy_dir) if os.path.isdir(policy_dir) else None

        # Resolve file-backed SQLite paths relative to this Bot, not the CLI's
        # working directory. Store and user memory must use the same path.
        store_config = endpoints_config.get("base_store", {})
        if (delegate_of is None and store_config.get("type", "").lower() == "sql"
                and store_config.get("dialect", "mysql+pymysql").startswith("sqlite")):
            database = store_config.get("db", "cota.db")
            if database != ":memory:":
                database = os.path.abspath(os.path.join(path, database))
                os.makedirs(os.path.dirname(database), exist_ok=True)
                store_config["db"] = database

        # Store
        if not store:
            store = Store.create(store_config)

        # LLMs — image endpoints are stored separately; they are not chat completion models.
        IMAGE_ENDPOINT_NAMES = {'image-generate', 'image-understanding'}
        llms = {}
        image_endpoints = {}
        for llm_name, config in endpoints_config.get("llms", {}).items():
            if llm_name in IMAGE_ENDPOINT_NAMES:
                image_endpoints[llm_name] = config
                continue
            logger.debug(f"Initializing LLM: {llm_name}")
            llms[llm_name] = LLM(config)
            llms[llm_name].name = llm_name

        knowledge = KnowledgeSource.load(path)

        # Embeddings
        embedding_clients = {}
        for emb_name, config in endpoints_config.get('embeddings', {}).items():
            from cota.llm.factory import endpoint_value
            embedding_clients[emb_name] = EmbeddingClient({
                'key': endpoint_value(config, 'key'),
                'apibase': endpoint_value(config, 'apibase'),
                'model': endpoint_value(config, 'model'),
                'dimensions': config.get('dimensions'),
            })

        # User memory
        user_memory = create_user_memory(endpoints_config) if delegate_of is None else None

        # Workspace
        workspace_path = os.path.abspath(os.path.join(path, "workspace"))
        os.makedirs(workspace_path, exist_ok=True)

        # Python extensions; Pi native tools are supplied by the execution environment.
        tool_registry = ToolRegistry()
        from cota.executor.tools.registry import ToolPolicy
        tool_config = agent_config.get('tools', {})
        tool_registry.set_policy(ToolPolicy(
            allow=tool_config.get('allow'), deny=tool_config.get('deny'),
        ))

        agent = cls(
            name=name,
            description=description,
            store=store,
            llms=llms,
            dialogue=dialogue,
            user_proxy=user_proxy,
            deploy=deploy,
            environment=environment,
        )

        agent.config_path = path
        agent.workspace_path = workspace_path
        agent._tool_registry = tool_registry
        agent.scheduler_enabled = delegate_of is None and tool_registry.is_allowed('schedule')
        if policy_index:
            tool_registry.register(PolicyTool(policy_index, agent))
        for spec in delegates:
            tool_registry.register(DelegatedBotTool(spec, deploy))
        skill_dir = os.path.abspath(os.path.join(path, 'skills'))
        agent.skill_paths = [skill_dir] if os.path.isdir(skill_dir) else []
        agent.user_memory = user_memory
        agent._image_endpoints = image_endpoints
        agent._embedding_clients = embedding_clients
        agent.knowledge = knowledge
        agent._policy_index = policy_index

        return agent

    # =========================================================================
    # Accessors
    # =========================================================================

    def get_tool_registry(self) -> ToolRegistry:
        if self._tool_registry is None:
            self._tool_registry = ToolRegistry()
        return self._tool_registry

    def llm_instance(self, llm_name: Optional[Text] = None) -> LLM:
        if llm_name is None:
            _, first_llm = next(iter(self.llms.items()))
            return first_llm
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
        if getattr(self, '_async_setup_done', False):
            return
        await self.init_embeddings()
        self._async_setup_done = True

    async def cleanup(self):
        try:
            if self._tool_registry:
                await self._tool_registry.cleanup()
        finally:
            closeable = []
            models = {id(model): model for model in (self.llms or {}).values()}
            closeable.extend(model.close() for model in models.values()
                             if callable(getattr(model, 'close', None)))
            closeable.extend(client.close() for client in self._embedding_clients.values())
            results = await asyncio.gather(*closeable, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result

    def create_processor(self, message_bus=None) -> Processor:
        return Processor(agent=self, store=self.store, message_bus=message_bus)

    @classmethod
    def merge_agent_config(cls, config):
        import copy
        validate_bot_config(config)
        default_config = copy.deepcopy(DEFAULT_CONFIG)
        def _merge(base, update):
            for key in update:
                if key in base and isinstance(base[key], dict) and isinstance(update[key], dict):
                    _merge(base[key], update[key])
                else:
                    base[key] = update[key]
            return base
        return _merge(default_config, config)
