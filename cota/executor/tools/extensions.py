"""Availability and public summaries of Pi extensions. Pi owns their schemas and execution."""
from cota.endpoints import IMAGE_ENDPOINTS, image_available

PI_EXTENSION_TOOLS = frozenset(('web_fetch', 'query_knowledge', *IMAGE_ENDPOINTS))


def extension_available(name, policy, *, knowledge, images):
    """Require both the Bot's current policy and the resource behind the tool."""
    if not policy.is_allowed(name):
        return False
    if name == 'query_knowledge':
        return knowledge is not None
    if name in IMAGE_ENDPOINTS:
        return image_available(images.get(IMAGE_ENDPOINTS[name]))
    return name == 'web_fetch'


def public_capabilities(agent):
    """Names and descriptions only. No per-user binding, schemas, credentials or source guidance."""
    registry = agent.get_tool_registry()
    knowledge = getattr(agent, 'knowledge', None)
    images = getattr(agent, '_image_endpoints', {})
    tools = [{'name': tool.name, 'description': tool.description}
             for tool in registry.get_allowed_tools()]
    for name in sorted(PI_EXTENSION_TOOLS):
        if not extension_available(name, registry, knowledge=knowledge, images=images):
            continue
        if name == 'query_knowledge':
            source = knowledge.catalog
            description = f"Look up facts in {source['name']}: {source['description']}"
        elif name == 'image_generate':
            settings = images[IMAGE_ENDPOINTS[name]]
            description = ('Generate an image from a text description, optionally using reference images.'
                           if settings.get('supports_references', True) else 'Generate an image from a text description.')
        elif name == 'image_understand':
            description = 'Analyze an image using a vision model and return a textual description or answer.'
        else:
            description = 'Fetch public URLs and return content as readable Markdown, pretty-printed JSON, or plain text.'
        tools.append({'name': name, 'description': description})
    return tools
