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


def get_builder_backend(project_dir: str) -> ClaudeInstance | CursorInstance:
    """Return Cursor Composer if available, otherwise Claude with builder role."""
    if CursorInstance.is_available():
        return get_builder_instance(project_dir)
    return get_claude_instance(project_dir, role="builder")


def get_chat_instance(project_dir: str) -> ClaudeInstance:
    return get_claude_instance(project_dir, role="default")


def stop_all_instances() -> None:
    """Stop all active Claude/Cursor subprocesses."""
    for inst in list(_instances.values()):
        inst.stop()
