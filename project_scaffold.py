"""Scaffold default directories and templates for new projects."""

from pathlib import Path

_SUPERPOWERS_README = """# Superpowers pipeline

This folder holds artifacts from the TeleClaudeBot Superpowers pipeline.

| Folder | Contents |
|--------|----------|
| `specs/` | Feature design documents (brainstorming output) |
| `plans/` | Implementation plans with checkbox tasks |
| `reviews/` | Code review reports |

Start a new feature from Telegram with `/idea <description>`.
"""


def scaffold_superpowers(project_dir: Path) -> None:
    """Create docs/superpowers/ tree for pipeline artifacts."""
    base = project_dir / "docs" / "superpowers"
    for sub in ("specs", "plans", "reviews"):
        (base / sub).mkdir(parents=True, exist_ok=True)

    readme = base / "README.md"
    if not readme.exists():
        readme.write_text(_SUPERPOWERS_README, encoding="utf-8")
