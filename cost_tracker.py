"""Daily API cost tracking and Telegram warnings."""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

from config import BOT_DIR, DAILY_COST_WARN_USD

log = logging.getLogger("cost-tracker")

_COST_FILE = BOT_DIR / ".daily_cost.json"


def _load() -> dict:
    if not _COST_FILE.exists():
        return {}
    try:
        return json.loads(_COST_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        log.warning("Could not read cost file: %s", e)
        return {}


def _save(data: dict) -> None:
    try:
        _COST_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as e:
        log.warning("Could not write cost file: %s", e)


def record_cost(amount_usd: float) -> tuple[float, bool]:
    """Add cost for today. Returns (daily_total, should_warn)."""
    if amount_usd <= 0:
        data = _load()
        today = date.today().isoformat()
        return float(data.get(today, {}).get("total_usd", 0)), False

    data = _load()
    today = date.today().isoformat()

    # Drop stale days (keep file small)
    data = {k: v for k, v in data.items() if k == today}

    entry = data.get(today, {"total_usd": 0.0, "warned": False})
    entry["total_usd"] = round(entry.get("total_usd", 0.0) + amount_usd, 6)
    data[today] = entry
    _save(data)

    total = entry["total_usd"]
    should_warn = total >= DAILY_COST_WARN_USD and not entry.get("warned", False)
    if should_warn:
        entry["warned"] = True
        data[today] = entry
        _save(data)

    return total, should_warn


def get_daily_total() -> float:
    """Return today's accumulated cost in USD."""
    data = _load()
    today = date.today().isoformat()
    return float(data.get(today, {}).get("total_usd", 0.0))
