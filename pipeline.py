"""Superpowers pipeline state machine — spec → plan → build → review."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

from agent_prompts import (
    PIPELINE_BUILD_DONE_MARKER,
    PIPELINE_PLAN_MARKER,
    PIPELINE_REVIEW_MARKER,
    PIPELINE_SPEC_MARKER,
)

PHASE_IDLE = "idle"
PHASE_BRAINSTORMING = "brainstorming"
PHASE_SPEC_REVIEW = "spec_review"
PHASE_PLANNING = "planning"
PHASE_PLAN_REVIEW = "plan_review"
PHASE_BUILDING = "building"
PHASE_REVIEWING = "reviewing"
PHASE_DONE = "done"

PLANNER_PHASES = frozenset({
    PHASE_BRAINSTORMING,
    PHASE_SPEC_REVIEW,
    PHASE_PLANNING,
    PHASE_PLAN_REVIEW,
})

PHASE_LABELS = {
    PHASE_IDLE: "Inattivo",
    PHASE_BRAINSTORMING: "Brainstorming (spec)",
    PHASE_SPEC_REVIEW: "Revisione spec",
    PHASE_PLANNING: "Scrittura piano",
    PHASE_PLAN_REVIEW: "Revisione piano",
    PHASE_BUILDING: "Build (Composer)",
    PHASE_REVIEWING: "Code review",
    PHASE_DONE: "Completato",
}

STATE_DIR = ".teleclaude"
STATE_FILE = "pipeline.json"
SPECS_DIR = "docs/superpowers/specs"
PLANS_DIR = "docs/superpowers/plans"
REVIEWS_DIR = "docs/superpowers/reviews"


@dataclass
class PipelineState:
    feature: str = ""
    phase: str = PHASE_IDLE
    idea: str = ""
    spec_path: str = ""
    plan_path: str = ""
    review_path: str = ""
    build_task: int = 0
    build_total: int = 0
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    def is_active(self) -> bool:
        return self.phase != PHASE_IDLE

    def uses_planner(self) -> bool:
        return self.phase in PLANNER_PHASES

    def touch(self) -> None:
        self.updated_at = datetime.now().isoformat(timespec="seconds")


def slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = re.sub(r"[\s_]+", "-", text)
    return text[:48].strip("-") or "feature"


def ensure_superpowers_dirs(project_dir: str | Path) -> None:
    root = Path(project_dir)
    for sub in (SPECS_DIR, PLANS_DIR, REVIEWS_DIR):
        (root / sub).mkdir(parents=True, exist_ok=True)
    (root / STATE_DIR).mkdir(parents=True, exist_ok=True)


def state_path(project_dir: str | Path) -> Path:
    return Path(project_dir) / STATE_DIR / STATE_FILE


def load_state(project_dir: str | Path) -> PipelineState:
    path = state_path(project_dir)
    if not path.exists():
        return PipelineState()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return PipelineState(**{k: data[k] for k in asdict(PipelineState()).keys() if k in data})
    except (OSError, json.JSONDecodeError, TypeError):
        return PipelineState()


def save_state(project_dir: str | Path, state: PipelineState) -> None:
    ensure_superpowers_dirs(project_dir)
    state.touch()
    state_path(project_dir).write_text(
        json.dumps(asdict(state), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def start_idea(project_dir: str | Path, idea: str) -> PipelineState:
    ensure_superpowers_dirs(project_dir)
    feature = slugify(idea)
    state = PipelineState(
        feature=feature,
        phase=PHASE_BRAINSTORMING,
        idea=idea.strip(),
    )
    save_state(project_dir, state)
    return state


def reset_pipeline(project_dir: str | Path) -> PipelineState:
    state = PipelineState()
    save_state(project_dir, state)
    return state


def count_plan_tasks(plan_path: str | Path) -> tuple[int, int]:
    """Return (completed, total) checkbox tasks in a plan file."""
    path = Path(plan_path)
    if not path.is_file():
        return 0, 0
    content = path.read_text(encoding="utf-8")
    pending = len(re.findall(r"^- \[ \]", content, re.MULTILINE))
    done = len(re.findall(r"^- \[x\]", content, re.MULTILINE | re.IGNORECASE))
    return done, pending + done


def pending_plan_tasks(plan_path: str | Path) -> int:
    """Return number of unchecked tasks in a plan file."""
    done, total = count_plan_tasks(plan_path)
    return max(0, total - done)


def extract_pipeline_markers(text: str) -> dict[str, str | bool]:
    """Parse PIPELINE_* markers from agent output."""
    result: dict[str, str | bool] = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(PIPELINE_SPEC_MARKER):
            result["spec"] = line[len(PIPELINE_SPEC_MARKER):].strip()
        elif line.startswith(PIPELINE_PLAN_MARKER):
            result["plan"] = line[len(PIPELINE_PLAN_MARKER):].strip()
        elif line.startswith(PIPELINE_REVIEW_MARKER):
            result["review"] = line[len(PIPELINE_REVIEW_MARKER):].strip()
        elif line.startswith(PIPELINE_BUILD_DONE_MARKER):
            result["build_done"] = True
    return result


def format_status(state: PipelineState, project_dir: str | Path) -> str:
    lines = [
        f"🔄 *Pipeline Superpowers*",
        f"Feature: `{state.feature or '—'}`",
        f"Fase: *{PHASE_LABELS.get(state.phase, state.phase)}*",
    ]
    if state.idea:
        lines.append(f"Idea: {state.idea[:120]}")
    if state.spec_path:
        lines.append(f"📄 Spec: `{state.spec_path}`")
    if state.plan_path:
        done, total = count_plan_tasks(Path(project_dir) / state.plan_path)
        lines.append(f"📋 Plan: `{state.plan_path}` ({done}/{total} task)")
    if state.review_path:
        lines.append(f"🔍 Review: `{state.review_path}`")
    return "\n".join(lines)


def default_spec_path(feature: str) -> str:
    today = date.today().isoformat()
    return f"{SPECS_DIR}/{today}-{feature}-design.md"


def default_plan_path(feature: str) -> str:
    today = date.today().isoformat()
    return f"{PLANS_DIR}/{today}-{feature}-plan.md"


def default_review_path(feature: str) -> str:
    today = date.today().isoformat()
    return f"{REVIEWS_DIR}/{today}-{feature}-review.md"
