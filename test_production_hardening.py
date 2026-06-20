"""Tests for production hardening utilities."""

import os
from pathlib import Path

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_CHAT_IDS", "1")
os.environ.setdefault("OPENAI_API_KEY", "test-key")

from project_utils import is_safe_project_name, resolve_project_dir, sanitize_new_project_name
from upload_policy import validate_upload


def test_rejects_traversal_names():
    assert not is_safe_project_name("..")
    assert not is_safe_project_name("../etc")
    assert not is_safe_project_name("foo/bar")
    assert resolve_project_dir("..", Path("/tmp/projects")) is None


def test_resolve_project_dir(tmp_path: Path):
    (tmp_path / "myapp").mkdir()
    assert resolve_project_dir("myapp", tmp_path) == (tmp_path / "myapp").resolve()
    assert resolve_project_dir("missing", tmp_path) is None


def test_sanitize_new_project_name():
    assert sanitize_new_project_name("My App") == "My_App"
    assert sanitize_new_project_name("../bad") is None


def test_upload_policy_blocks_large_and_executable():
    ok, _ = validate_upload("readme.md", 100)
    assert ok

    ok, reason = validate_upload("virus.exe", 100)
    assert not ok
    assert "non consentito" in reason

    ok, reason = validate_upload("big.zip", 50 * 1024 * 1024)
    assert not ok
    assert "grande" in reason
