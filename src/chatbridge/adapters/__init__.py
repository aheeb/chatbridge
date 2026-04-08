"""Per-tool adapters."""
from chatbridge.adapters.base import Adapter
from chatbridge.adapters.claude_code import ClaudeCodeAdapter
from chatbridge.adapters.codex import CodexAdapter
from chatbridge.adapters.cursor import CursorAdapter
from chatbridge.adapters.opencode import OpencodeAdapter
from chatbridge.adapters.t3 import T3Adapter

ALL_ADAPTERS: list[type[Adapter]] = [
    OpencodeAdapter,
    T3Adapter,
    CursorAdapter,
    CodexAdapter,
    ClaudeCodeAdapter,
]
ADAPTERS_BY_NAME: dict[str, type[Adapter]] = {cls.name: cls for cls in ALL_ADAPTERS}
ADAPTERS_BY_PREFIX: dict[str, type[Adapter]] = {cls.prefix: cls for cls in ALL_ADAPTERS}

__all__ = [
    "Adapter",
    "OpencodeAdapter",
    "T3Adapter",
    "CursorAdapter",
    "CodexAdapter",
    "ClaudeCodeAdapter",
    "ALL_ADAPTERS",
    "ADAPTERS_BY_NAME",
    "ADAPTERS_BY_PREFIX",
]
