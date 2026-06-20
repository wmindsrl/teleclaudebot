"""Tests for deploy skill detection and cost tracking."""

import os
from pathlib import Path

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_CHAT_IDS", "1")
os.environ.setdefault("OPENAI_API_KEY", "test-key")

import cost_tracker
from deploy import build_deploy_prompt, has_deploy_skill
from project_scaffold import scaffold_superpowers


def test_has_deploy_skill(tmp_path: Path):
    assert not has_deploy_skill(str(tmp_path))
    skill = tmp_path / ".claude" / "commands" / "deploy.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Deploy\n", encoding="utf-8")
    assert has_deploy_skill(str(tmp_path))


def test_build_deploy_prompt():
    assert "/deploy" in build_deploy_prompt()
    assert ".claude/commands/deploy.md" in build_deploy_prompt()


def test_record_cost_warns_once(tmp_path, monkeypatch):
    monkeypatch.setattr(cost_tracker, "_COST_FILE", tmp_path / "cost.json")
    monkeypatch.setattr(cost_tracker, "DAILY_COST_WARN_USD", 1.0)

    total, warn = cost_tracker.record_cost(0.5)
    assert total == 0.5
    assert warn is False

    total, warn = cost_tracker.record_cost(0.6)
    assert total == 1.1
    assert warn is True

    total, warn = cost_tracker.record_cost(0.5)
    assert total == 1.6
    assert warn is False


def test_scaffold_superpowers(tmp_path: Path):
    scaffold_superpowers(tmp_path)
    base = tmp_path / "docs" / "superpowers"
    assert (base / "specs").is_dir()
    assert (base / "plans").is_dir()
    assert (base / "reviews").is_dir()
    assert (base / "README.md").is_file()
