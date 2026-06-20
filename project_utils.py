"""Safe project path resolution and name validation."""

from __future__ import annotations

import re
from pathlib import Path

_INVALID_CHARS = re.compile(r'[<>:"|?*\x00]')
_RESERVED_NAMES = {"", ".", ".."}


def is_safe_project_name(name: str) -> bool:
    """Return True if name is safe for use as a single project directory segment."""
    if not name or name in _RESERVED_NAMES:
        return False
    if "/" in name or "\\" in name or ".." in name:
        return False
    if name.startswith("."):
        return False
    if _INVALID_CHARS.search(name):
        return False
    return True


def sanitize_new_project_name(raw: str) -> str | None:
    """Normalize user input for a new project name, or None if invalid."""
    name = raw.strip().replace(" ", "_").replace("/", "_")
    if not is_safe_project_name(name):
        return None
    return name


def resolve_project_dir(name: str, base_dir: Path) -> Path | None:
    """Resolve a project name to a directory under base_dir, or None if invalid."""
    if not is_safe_project_name(name):
        return None

    base = base_dir.resolve()
    target = (base_dir / name).resolve()
    if not target.is_relative_to(base):
        return None
    if not target.is_dir():
        return None
    return target


def project_name_from_dir(project_dir: str) -> str:
    return Path(project_dir).name
