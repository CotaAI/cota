"""One Bot definition for both offline checking and runtime resource binding."""
from dataclasses import dataclass
from pathlib import Path

from cota.config import resolve_agent_config
from cota.delegation import DelegateSpec, DelegatedBotTool, discover_delegates, validate_delegation
from cota.endpoints import channel_config, store_config, validate_models
from cota.executor.environment import DEFAULT_DEPLOY, ExecutionEnvironment
from cota.executor.tools import ToolPolicy, ToolRegistry
from cota.knowledge import KnowledgeSource
from cota.policy import PolicyIndex, PolicyTool
from cota.yaml_io import read_mapping


@dataclass(repr=False)
class BotDefinition:
    """Validated local resources. No Store, network clients or running child Bots."""
    root: Path
    config: dict
    endpoints: dict
    channels: dict
    environment: ExecutionEnvironment
    tools: ToolPolicy
    delegates: list[DelegateSpec]
    knowledge: KnowledgeSource | None
    policy: PolicyIndex | None

    @property
    def deploy(self):
        return self.config.get('deploy', DEFAULT_DEPLOY)

    @classmethod
    def load(cls, path, *, delegate_of=None, warnings=None):
        root = Path(path).expanduser().resolve()
        config, environment, tools = resolve_agent_config(read_mapping(root / 'agent.yml'), base_path=root)
        endpoints = read_mapping(root / 'endpoints.yml')
        validate_models(endpoints, config['dialogue'], warnings=warnings)
        endpoints['base_store'] = store_config(root, endpoints)
        channels = channel_config(config, endpoints)
        delegates = discover_delegates(root)
        validate_delegation(delegate_of, delegates, config['dialogue'], environment.type)
        return cls(root, config, endpoints, channels, environment, tools, delegates,
                   KnowledgeSource.load(root), PolicyIndex.build(root / 'policy'))

    def tool_registry(self, agent=None):
        registry = ToolRegistry()
        registry.set_policy(self.tools)
        if self.policy:
            registry.register(PolicyTool(self.policy, agent))
        for spec in self.delegates:
            registry.register(DelegatedBotTool(spec, self.deploy))
        return registry
