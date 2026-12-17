"""Validate the supported Bot contract before creating runtime resources."""
from copy import deepcopy
import re
from math import isfinite

from cota.constant import DEFAULT_CONFIG


PROMPT_VARIABLES = {
    'task_description', 'agent_description', 'user_context_text', 'session_summary',
    'latest_user_query', 'compressed_history', 'history_messages',
}


def _object(value, allowed, path):
    if not isinstance(value, dict):
        raise ValueError(f'{path} must be an object')
    unknown = set(value) - set(allowed)
    if unknown:
        raise ValueError(f'Unsupported {path} keys: {sorted(unknown)}; use the Skill/Tool/Policy contract')


def _names(value, path):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise ValueError(f'{path} must be a list of nonempty names')


def validate_runtime_selection(dialogue):
    engine = (dialogue or {}).get('runtime', 'pi')
    if engine == 'legacy':
        raise ValueError('dialogue.runtime=legacy was removed; set dialogue.runtime to pi or omit it.')
    if engine != 'pi':
        raise ValueError(f'Unknown dialogue.runtime: {engine}')


def validate_bot_config(config, *, base_path='.'):
    resolve_agent_config(config, base_path=base_path)


def resolve_agent_config(config, *, base_path='.'):
    """Validate and bind paths once, without opening any runtime resources."""
    _object(config, {'system', 'dialogue', 'tools', 'policy', 'channels', 'user_proxy', 'environment', 'deploy'}, 'agent')
    from cota.executor.environment import DEFAULT_DEPLOY, ExecutionEnvironment, NATIVE_TOOLS
    environment = ExecutionEnvironment.for_deployment(
        config.get('deploy', DEFAULT_DEPLOY), config.get('environment', {}), base_path=base_path)
    _validate_system(config.get('system', {}))
    _validate_dialogue(config.get('dialogue', {}))
    tools = config.get('tools', {})
    _object(tools, {'allow', 'deny'}, 'tools')
    for key, value in tools.items():
        _names(value, f'tools.{key}')
        if set(value) & NATIVE_TOOLS:
            raise ValueError('Configure Pi native tools through environment, not tools.allow/deny')
    from cota.executor.tools.registry import ToolPolicy
    policy = ToolPolicy(**tools)
    if not isinstance(config.get('channels', {}), dict):
        raise ValueError('channels must be an object')
    _object(config.get('user_proxy', {}), {'description'}, 'user_proxy')

    merged = deepcopy(DEFAULT_CONFIG)
    for key, value in deepcopy(config).items():
        if key in merged:
            merged[key].update(value)
        else:
            merged[key] = value
    return merged, environment, policy


def _validate_system(system):
    _object(system, {'name', 'description', 'version'}, 'system')
    for key, value in system.items():
        if not isinstance(value, str):
            raise ValueError(f'system.{key} must be text')
        if key == 'version' and not 0 < len(value.strip()) <= 255:
            raise ValueError('system.version must contain 1–255 characters')


def _validate_dialogue(dialogue):
    _object(dialogue, {'runtime', 'llm', 'prompt', 'max_iterations', 'max_tokens', 'pi_node',
                      'run_timeout_seconds', 'compaction',
                      'mode', 'response', 'use_proxy_user', 'max_proxy_step', 'proxy_prompt'}, 'dialogue')
    for key in ('max_iterations', 'max_tokens', 'max_proxy_step'):
        if key in dialogue and (type(dialogue[key]) is not int or dialogue[key] < 1):
            raise ValueError(f'dialogue.{key} must be a positive integer')
    _validate_compaction(dialogue.get('compaction', {}))
    if 'run_timeout_seconds' in dialogue:
        value = dialogue['run_timeout_seconds']
        if type(value) not in (int, float) or not isfinite(value) or value <= 0:
            raise ValueError('dialogue.run_timeout_seconds must be positive and finite')
    validate_runtime_selection(dialogue)
    for key in ('llm', 'prompt', 'pi_node', 'proxy_prompt'):
        if key in dialogue and not isinstance(dialogue[key], str):
            raise ValueError(f'dialogue.{key} must be text')
    if dialogue.get('mode', 'direct') not in ('direct', 'group'):
        raise ValueError('dialogue.mode must be direct or group')
    if dialogue.get('response', 'passive') not in ('passive', 'proactive'):
        raise ValueError('dialogue.response must be passive or proactive')
    if 'use_proxy_user' in dialogue and type(dialogue['use_proxy_user']) is not bool:
        raise ValueError('dialogue.use_proxy_user must be boolean')
    variables = set(re.findall(r'\{\{(\w+)\}\}', dialogue.get('prompt', '')))
    if variables - PROMPT_VARIABLES:
        raise ValueError(f'Unsupported prompt variables: {sorted(variables - PROMPT_VARIABLES)}')


def _validate_compaction(compaction):
    _object(compaction, {'trigger_tokens', 'reserve_tokens', 'keep_recent_tokens', 'max_tokens', 'max_request_bytes',
                         'max_images', 'max_image_bytes'}, 'dialogue.compaction')
    for key, value in compaction.items():
        if type(value) is not int or value < 1:
            raise ValueError(f'dialogue.compaction.{key} must be a positive integer')
    if compaction.get('trigger_tokens', 2) < 2:
        raise ValueError('dialogue.compaction.trigger_tokens must be at least 2')
    if ('max_tokens' in compaction and 'reserve_tokens' in compaction
            and compaction['max_tokens'] > compaction['reserve_tokens']):
        raise ValueError('dialogue.compaction.max_tokens must fit reserve_tokens')
    if compaction.get('max_request_bytes', 0) > 64 * 1024 * 1024:
        raise ValueError('dialogue.compaction.max_request_bytes must not exceed 64 MiB')
