"""Strict YAML parsing shared by Bot configuration, Policy and evaluation."""
from pathlib import Path

import yaml


class StrictLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ValueError('YAML object keys must be strings')
            if key in seen:
                raise ValueError(f'Duplicate YAML key: {key}; use separate ordered list items')
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def read_yaml(path):
    path = Path(path)
    try:
        return yaml.load(path.read_text(encoding='utf-8'), Loader=StrictLoader)
    except (yaml.YAMLError, ValueError):
        # Parser excerpts and even duplicate key names may contain credentials.
        raise ValueError(f'{path}: invalid YAML or duplicate key') from None


def read_mapping(path):
    data = read_yaml(path)
    if not isinstance(data, dict):
        raise ValueError(f'{path}: expected a YAML mapping')
    return data
