"""YAML files that people write by hand."""
from __future__ import annotations

from typing import Any

import yaml


class UniqueKeyLoader(yaml.SafeLoader):
    """`yaml.SafeLoader` silently keeps the last of two equal keys: a second `limits:` would replace the first."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        self._no_key_twice(node)
        return super().construct_mapping(node, deep=deep)

    def _no_key_twice(self, node: yaml.Node) -> None:
        if isinstance(node, yaml.MappingNode):
            seen: set[Any] = set()
            for key_node, value in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    for merged in value.value if isinstance(value, yaml.SequenceNode) else [value]:
                        self._no_key_twice(merged)
                    continue
                key = self.construct_object(key_node, deep=True)
                try:
                    double = key in seen
                    seen.add(key)
                except TypeError:                           # not hashable: PyYAML has its own message for that
                    continue
                if double:
                    raise yaml.constructor.ConstructorError(
                        "while reading a mapping", node.start_mark, f"found {key!r} twice", key_node.start_mark)
