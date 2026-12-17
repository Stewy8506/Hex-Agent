"""Compatibility module aliasing ActiveGraphifyAdapter and symbol utilities."""

from .graphify import (
    ActiveGraphifyAdapter,
    GraphifyUpstreamRunner,
    SymbolDef,
    detect_languages_in_workspace,
    get_god_nodes,
)

__all__ = [
    "ActiveGraphifyAdapter",
    "SymbolDef",
    "GraphifyUpstreamRunner",
    "get_god_nodes",
    "detect_languages_in_workspace",
]
