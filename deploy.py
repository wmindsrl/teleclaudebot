"""Deploy skill runner — executes project deploy via Claude Code slash command."""

from pathlib import Path

DEPLOY_SKILL_REL = ".claude/commands/deploy.md"


def has_deploy_skill(project_dir: str) -> bool:
    """Return True if the project defines a deploy skill."""
    return (Path(project_dir) / DEPLOY_SKILL_REL).is_file()


def build_deploy_prompt() -> str:
    """Prompt sent to Claude to run the project's deploy skill."""
    return (
        f"Run the deploy skill at `{DEPLOY_SKILL_REL}` (slash command `/deploy`).\n"
        "Follow its instructions exactly. Report success, errors, and any URLs produced."
    )
