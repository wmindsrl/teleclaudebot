"""Orchestrate Superpowers pipeline phases: spec → plan → build → review."""

from __future__ import annotations

import logging
from pathlib import Path

from agent_registry import get_builder_backend, get_claude_instance
from claude_bridge import ClaudeInstance, extract_text_from_events
from cursor_bridge import CursorInstance
from pipeline import (
    PHASE_BRAINSTORMING,
    PHASE_BUILDING,
    PHASE_DONE,
    PHASE_PLANNING,
    PHASE_PLAN_REVIEW,
    PHASE_REVIEWING,
    PHASE_SPEC_REVIEW,
    PipelineState,
    count_plan_tasks,
    default_plan_path,
    default_review_path,
    default_spec_path,
    extract_pipeline_markers,
    load_state,
    save_state,
)

log = logging.getLogger("pipeline-runner")

BRAINSTORM_PROMPT = (
    "Use superpowers:brainstorming (or follow the same workflow) for this feature request.\n"
    "User request: {idea}\n\n"
    "Ask clarifying questions ONE at a time. When the design is approved by dialogue, "
    "write the spec to docs/superpowers/specs/ and output the PIPELINE_SPEC marker."
)

PLAN_PROMPT = (
    "The user approved the spec at `{spec_path}`.\n"
    "Use superpowers:writing-plans to create an implementation plan.\n"
    "Save to docs/superpowers/plans/ and output the PIPELINE_PLAN marker."
)

BUILD_PROMPT = (
    "Read the approved plan at `{plan_path}`.\n"
    "Execute the next unchecked task (`- [ ]`). Mark it `[x]` with today's date when done.\n"
    "Run tests if the plan requires it. Commit with a clear message."
)

REVIEW_PROMPT = (
    "Review recent changes against:\n"
    "- Spec: `{spec_path}`\n"
    "- Plan: `{plan_path}`\n\n"
    "Use superpowers:requesting-code-review approach. READ ONLY — do not edit code.\n"
    "Save report to docs/superpowers/reviews/ and output the PIPELINE_REVIEW marker."
)


def apply_markers(state: PipelineState, text: str, project_dir: str) -> PipelineState:
    """Update pipeline state from agent output markers."""
    markers = extract_pipeline_markers(text)
    root = Path(project_dir)

    if spec := markers.get("spec"):
        state.spec_path = spec
        if state.phase == PHASE_BRAINSTORMING:
            state.phase = PHASE_SPEC_REVIEW
        if not (root / spec).is_file():
            log.warning("Spec marker points to missing file: %s", spec)

    if plan := markers.get("plan"):
        state.plan_path = plan
        if state.phase == PHASE_PLANNING:
            state.phase = PHASE_PLAN_REVIEW
        done, total = count_plan_tasks(root / plan)
        state.build_task = done
        state.build_total = total

    if review := markers.get("review"):
        state.review_path = review
        if state.phase == PHASE_REVIEWING:
            state.phase = PHASE_DONE

    if markers.get("build_done"):
        state.phase = PHASE_REVIEWING

    save_state(project_dir, state)
    return state


def approve_spec(state: PipelineState, project_dir: str) -> tuple[PipelineState, str]:
    if not state.spec_path:
        state.spec_path = default_spec_path(state.feature)
    state.phase = PHASE_PLANNING
    save_state(project_dir, state)
    return state, PLAN_PROMPT.format(spec_path=state.spec_path)


def revise_spec(state: PipelineState, project_dir: str) -> PipelineState:
    state.phase = PHASE_BRAINSTORMING
    save_state(project_dir, state)
    return state


def approve_plan(state: PipelineState, project_dir: str) -> PipelineState:
    if not state.plan_path:
        state.plan_path = default_plan_path(state.feature)
    state.phase = PHASE_BUILDING
    done, total = count_plan_tasks(Path(project_dir) / state.plan_path)
    state.build_task = done
    state.build_total = total
    save_state(project_dir, state)
    return state


def revise_plan(state: PipelineState, project_dir: str) -> tuple[PipelineState, str]:
    state.phase = PHASE_PLANNING
    save_state(project_dir, state)
    return state, PLAN_PROMPT.format(spec_path=state.spec_path)


def start_build_prompt(state: PipelineState) -> str:
    return BUILD_PROMPT.format(plan_path=state.plan_path)


def start_review_prompt(state: PipelineState) -> str:
    return REVIEW_PROMPT.format(
        spec_path=state.spec_path,
        plan_path=state.plan_path,
    )


def start_review_phase(state: PipelineState, project_dir: str) -> tuple[PipelineState, str]:
    state.phase = PHASE_REVIEWING
    if not state.review_path:
        state.review_path = default_review_path(state.feature)
    save_state(project_dir, state)
    return state, start_review_prompt(state)


def planner_for_state(project_dir: str) -> ClaudeInstance:
    return get_claude_instance(project_dir, role="planner")


def reviewer_for_state(project_dir: str) -> ClaudeInstance:
    return get_claude_instance(project_dir, role="reviewer")


def builder_for_state(project_dir: str) -> ClaudeInstance | CursorInstance:
    return get_builder_backend(project_dir)


def brainstorm_prompt(idea: str) -> str:
    return BRAINSTORM_PROMPT.format(idea=idea)


def after_agent_response(
    project_dir: str,
    events: list[dict],
    instance: ClaudeInstance | CursorInstance,
) -> PipelineState:
    text = extract_text_from_events(events)
    state = load_state(project_dir)
    if not state.is_active() or not text:
        return state
    return apply_markers(state, text, project_dir)
