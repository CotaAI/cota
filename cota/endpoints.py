"""Resolve deployment settings without constructing providers or opening databases."""
from pathlib import Path

from cota.llm.factory import endpoint_value, validate_chat_options


IMAGE_ENDPOINTS = {
    'image_generate': 'image-generate',
    'image_understand': 'image-understanding',
}


def image_available(settings):
    return isinstance(settings, dict) and all(
        isinstance(settings.get(key), str) and settings[key].strip() for key in ('key', 'apibase', 'model'))


def channel_config(agent, endpoints):
    """Overlay deployment values on the defaults of each named channel."""
    result = {}
    for filename, document in (('agent.yml', agent), ('endpoints.yml', endpoints)):
        channels = document.get('channels', {})
        if not isinstance(channels, dict):
            raise ValueError(f'{filename}: channels must be a mapping')
        for name, settings in channels.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(settings, dict):
                raise ValueError(f'{filename}: channels entries must be named mappings')
            result.setdefault(name, {}).update(settings)
    return result


def store_config(root, endpoints):
    """Bind SQLite to the Bot directory, including for read-only workbench commands."""
    settings = endpoints.get('base_store', {})
    if not isinstance(settings, dict) or str(settings.get('type', 'memory')).lower() not in ('memory', 'sql'):
        raise ValueError('endpoints.yml: base_store.type must be memory or sql')
    interval = settings.get('snapshot_interval', 100)
    if type(interval) is not int or interval < 1:
        raise ValueError('endpoints.yml: base_store.snapshot_interval must be a positive integer')
    if settings.get('type', 'memory').lower() == 'memory':
        return {'type': 'memory', 'snapshot_interval': interval}
    from cota.store.sql import sql_options
    options = sql_options(settings)
    if options['dialect'].startswith('sqlite') and options['db'] != ':memory:':
        options['db'] = str((Path(root) / options['db']).absolute())
    return {'type': 'sql', 'snapshot_interval': interval, **options}


def validate_models(endpoints, dialogue, *, warnings=None):
    """Offline checks allow blank credentials. SDK-only Bots may omit llms."""
    llms = endpoints.get('llms', {})
    if not isinstance(llms, dict):
        raise ValueError('endpoints.yml: expected llms mapping')
    chat = llms.keys() - IMAGE_ENDPOINTS.values()
    if (warnings is not None and not chat) or ('llm' in dialogue and dialogue['llm'] not in chat):
        raise ValueError('endpoints.yml: llms must include the dialogue.llm chat model')
    for section in ('llms', 'embeddings'):
        models = endpoints.get(section, {})
        if not isinstance(models, dict):
            raise ValueError(f'endpoints.yml: expected {section} mapping')
        for name, settings in models.items():
            label = f'endpoints.yml {section}.{name}'
            if not name.strip() or not isinstance(settings, dict):
                raise ValueError(f'{label}: expected named mapping')
            image = section == 'llms' and name not in chat
            if section == 'llms' and not image:
                validate_chat_options(settings)
            missing = []
            for field in ('model', 'apibase', 'key'):
                if settings.get(field) in ('', None) and (warnings is not None or image):
                    missing.append(field)
                else:
                    endpoint_value(settings, field)
            if missing and warnings is not None:
                warnings.append(f'{label} 待填写 {", ".join(missing)}')
