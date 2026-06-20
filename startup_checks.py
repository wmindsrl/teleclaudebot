"""Runtime dependency and environment validation before bot startup."""

from __future__ import annotations

import logging
import shutil
import sys
import tempfile
from pathlib import Path

from config import ALLOWED_CHAT_IDS, PROJECTS_BASE_DIR

log = logging.getLogger("startup")


def run_startup_checks() -> None:
    """Validate environment; exit with code 1 on fatal issues."""
    errors: list[str] = []

    if not ALLOWED_CHAT_IDS:
        errors.append("ALLOWED_CHAT_IDS is empty")

    if shutil.which("claude") is None:
        errors.append("Claude CLI (`claude`) not found in PATH")

    try:
        PROJECTS_BASE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        errors.append(f"Cannot create PROJECTS_BASE_DIR ({PROJECTS_BASE_DIR}): {e}")

    if PROJECTS_BASE_DIR.exists():
        if not PROJECTS_BASE_DIR.is_dir():
            errors.append(f"PROJECTS_BASE_DIR is not a directory: {PROJECTS_BASE_DIR}")
        elif not os_writable(PROJECTS_BASE_DIR):
            errors.append(f"PROJECTS_BASE_DIR is not writable: {PROJECTS_BASE_DIR}")

    if errors:
        for msg in errors:
            log.error("Startup check failed: %s", msg)
        print("Startup checks failed:", file=sys.stderr)
        for msg in errors:
            print(f"  - {msg}", file=sys.stderr)
        sys.exit(1)

    log.info(
        "Startup checks OK (projects=%s, claude=%s, cursor=%s)",
        PROJECTS_BASE_DIR,
        shutil.which("claude"),
        shutil.which("agent") or "not installed",
    )


def os_writable(path: Path) -> bool:
    try:
        with tempfile.NamedTemporaryFile(dir=path, delete=True):
            pass
        return True
    except OSError:
        return False
