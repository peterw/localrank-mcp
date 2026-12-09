"""Per-request auth and usage context shared by HTTP, stdio, and tools."""

from contextvars import ContextVar

current_token: ContextVar[str] = ContextVar("current_token", default="")
current_api_key: ContextVar[str] = ContextVar("current_api_key", default="")
current_tool: ContextVar[str] = ContextVar("current_tool", default="")
current_scopes: ContextVar[tuple[str, ...]] = ContextVar("current_scopes", default=())

CLIENT_VERSION = "0.3.0"
_transport = "stdio"


def set_transport(name: str) -> None:
    global _transport
    _transport = name


def get_transport() -> str:
    return _transport


def client_user_agent() -> str:
    tool = current_tool.get() or "none"
    return f"localrank-mcp/{CLIENT_VERSION} (transport={_transport}; tool={tool})"
