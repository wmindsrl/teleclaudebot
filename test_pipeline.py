"""Tests for Superpowers pipeline state machine."""

import os
from pathlib import Path

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_CHAT_IDS", "1")
os.environ.setdefault("OPENAI_API_KEY", "test-key")

import pipeline
from pipeline_runner import apply_markers, approve_spec, brainstorm_prompt


def test_slugify():
    assert pipeline.slugify("Login con Google!") == "login-con-google"
    assert pipeline.slugify("   ") == "feature"


def test_pipeline_markers(tmp_path: Path):
    state = pipeline.PipelineState(feature="login", phase=pipeline.PHASE_BRAINSTORMING)
    text = (
        "Design complete.\n"
        "PIPELINE_SPEC: docs/superpowers/specs/2026-06-20-login-design.md\n"
    )
    state = apply_markers(state, text, tmp_path)
    assert state.phase == pipeline.PHASE_SPEC_REVIEW
    assert state.spec_path.endswith("-login-design.md")


def test_approve_spec_moves_to_planning(tmp_path: Path):
    state = pipeline.PipelineState(
        feature="login",
        phase=pipeline.PHASE_SPEC_REVIEW,
        spec_path="docs/superpowers/specs/x.md",
    )
    pipeline.save_state(tmp_path, state)
    loaded, prompt = approve_spec(state, tmp_path)
    assert loaded.phase == pipeline.PHASE_PLANNING
    assert "x.md" in prompt


def test_pending_plan_tasks(tmp_path: Path):
    plan = tmp_path / "plan.md"
    plan.write_text(
        "- [x] done\n- [ ] pending\n- [ ] another\n",
        encoding="utf-8",
    )
    assert pipeline.pending_plan_tasks(plan) == 2
    assert pipeline.count_plan_tasks(plan) == (1, 3)


def test_brainstorm_prompt_includes_idea():
    assert "OAuth" in brainstorm_prompt("Add OAuth login")
