"""Agent instance registry — one session per project and role."""

from claude_bridge import ClaudeInstance
from cursor_bridge import CursorInstance

_instances: dict[tuple[str, str], ClaudeInstance | CursorInstance] = {}


def get_claude_instance(project_dir: str, role: str = "default") -> ClaudeInstance:
    key = (project_dir, f"claude:{role}")
    if key not in _instances:
        _instances[key] = ClaudeInstance(project_dir, role=role)
    return _instances[key]  # type: ignore[return-value]


def get_builder_instance(project_dir: str) -> CursorInstance:
    key = (project_dir, "cursor:builder")
    if key not in _instances:
        _instances[key] = CursorInstance(project_dir)
    return _instances[key]  # type: ignore[return-value]


def get_chat_instance(project_dir: str) -> ClaudeInstance:
    return get_claude_instance(project_dir, role="default")
