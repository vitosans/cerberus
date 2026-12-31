"""One adapter per tool, looked up by tool."""

from cerberus.adapters.agy import AgyAdapter
from cerberus.adapters.base import Adapter, build_env, session_env
from cerberus.adapters.claude import ClaudeAdapter
from cerberus.adapters.codex import CodexAdapter
from cerberus.models import Tool

__all__ = [
    "ADAPTERS",
    "Adapter",
    "NoAdapter",
    "adapter_for",
    "build_env",
    "session_env",
]

ADAPTERS: dict[Tool, Adapter] = {
    Tool.CLAUDE: ClaudeAdapter(),
    Tool.CODEX: CodexAdapter(),
    Tool.AGY: AgyAdapter(),
}


class NoAdapter(Exception):
    """Cerberus cannot drive this tool."""


def adapter_for(tool: Tool) -> Adapter:
    try:
        return ADAPTERS[tool]
    except KeyError:
        raise NoAdapter(f"no adapter for {tool.value} yet") from None
