"""Centralized configuration for TeleClaudeBot v2."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(f"Missing required env var: {name}", file=sys.stderr)
        print(f"Set {name} in .env or environment", file=sys.stderr)
        sys.exit(1)
    return value


TELEGRAM_BOT_TOKEN = _require_env("TELEGRAM_BOT_TOKEN")
ALLOWED_CHAT_IDS = {int(x.strip()) for x in _require_env("ALLOWED_CHAT_IDS").split(",")}
PROJECTS_BASE_DIR = Path(os.environ.get("PROJECTS_BASE_DIR", "/home/marco/projects"))
OPENAI_API_KEY = _require_env("OPENAI_API_KEY")
WHISPER_LANGUAGE = os.environ.get("WHISPER_LANGUAGE", "it")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "opus")
DAILY_COST_WARN_USD = float(os.environ.get("DAILY_COST_WARN_USD", "5.0"))
DRAFT_STREAMING_ENABLED = os.environ.get("DRAFT_STREAMING_ENABLED", "true").lower() in (
    "1", "true", "yes",
)
DRAFT_UPDATE_INTERVAL_MS = int(os.environ.get("DRAFT_UPDATE_INTERVAL_MS", "300"))
CURSOR_MODEL = os.environ.get("CURSOR_MODEL", "composer-2.5")
PIPELINE_AUTO_ADVANCE = os.environ.get("PIPELINE_AUTO_ADVANCE", "false").lower() in (
    "1", "true", "yes",
)
BUILD_MAX_CHAIN = int(os.environ.get("BUILD_MAX_CHAIN", "50"))

BOT_DIR = Path(__file__).parent
LOG_DIR = Path(os.environ.get("LOG_DIR", str(BOT_DIR / "logs")))
MAX_UPLOAD_MB = float(os.environ.get("MAX_UPLOAD_MB", "10"))
MAX_UPLOAD_BYTES = int(MAX_UPLOAD_MB * 1024 * 1024)
ADMIN_CHAT_ID = next(iter(ALLOWED_CHAT_IDS))
