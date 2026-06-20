#!/usr/bin/env python3
"""TeleClaudeBot v2 — Thin Telegram bridge to persistent Claude Code sessions."""

import asyncio
import functools
import logging
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from telegram import (
    Update, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton,
)
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler,
    MessageHandler, ContextTypes, filters,
)
from telegram.constants import ParseMode, ChatAction

from config import (
    TELEGRAM_BOT_TOKEN, ALLOWED_CHAT_IDS, PROJECTS_BASE_DIR,
    WHISPER_LANGUAGE, BOT_DIR, LOG_DIR, DRAFT_STREAMING_ENABLED, PIPELINE_AUTO_ADVANCE,
    BUILD_MAX_CHAIN, DAILY_COST_WARN_USD,
)
from claude_bridge import (
    ClaudeInstance, extract_text_from_events, extract_buttons, extract_task_markers,
    OnPartialCallback,
)
from cursor_bridge import CursorInstance
from agent_registry import get_chat_instance, stop_all_instances
from cost_tracker import record_cost
from deploy import build_deploy_prompt, has_deploy_skill
from project_scaffold import scaffold_superpowers
from project_utils import resolve_project_dir, sanitize_new_project_name
from startup_checks import run_startup_checks
from upload_policy import validate_upload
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
    format_status,
    load_state,
    pending_plan_tasks,
    reset_pipeline,
    save_state,
    start_idea,
)
from pipeline_runner import (
    after_agent_response,
    approve_plan,
    approve_spec,
    brainstorm_prompt,
    builder_for_state,
    planner_for_state,
    PLAN_PROMPT,
    reviewer_for_state,
    revise_plan,
    revise_spec,
    start_build_prompt,
    start_review_phase,
)

# ── Logging ───────────────────────────────────────────────────────────────────

LOG_DIR.mkdir(parents=True, exist_ok=True)
_LOG_FILE = LOG_DIR / "bot.log"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
_file_handler = RotatingFileHandler(
    _LOG_FILE, maxBytes=5_000_000, backupCount=3, encoding="utf-8",
)
_file_handler.setFormatter(logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
logging.getLogger().addHandler(_file_handler)
log = logging.getLogger("claude-bot")

try:
    os.chmod(LOG_DIR, 0o700)
    if _LOG_FILE.exists():
        os.chmod(_LOG_FILE, 0o600)
except OSError:
    pass

run_startup_checks()

# ── PID guard ─────────────────────────────────────────────────────────────────

_PID_FILE = BOT_DIR / ".bot.pid"


def _kill_stale_instances():
    my_pid = os.getpid()
    if _PID_FILE.exists():
        try:
            old_pid = int(_PID_FILE.read_text().strip())
            if old_pid != my_pid:
                os.kill(old_pid, signal.SIGTERM)
                log.info("Killed stale bot (PID %s)", old_pid)
                time.sleep(1)
        except (ValueError, ProcessLookupError, PermissionError):
            pass
    _PID_FILE.write_text(str(my_pid))


_kill_stale_instances()

# ── State ─────────────────────────────────────────────────────────────────────

# Per-project Claude instances
claude_instances: dict[str, ClaudeInstance] = {}

# Per-chat active project
_LAST_PROJECT_DIR = BOT_DIR / ".last_projects"

user_state: dict[int, dict] = {}

# Projects where Claude was intentionally stopped (in-memory only)
_stopped_projects: set[str] = set()


def mark_project_stopped(project_dir: str) -> None:
    _stopped_projects.add(project_dir)


def mark_project_started(project_dir: str) -> None:
    _stopped_projects.discard(project_dir)


def is_project_stopped(project_dir: str) -> bool:
    return project_dir in _stopped_projects


def _save_last_project(chat_id: int, project_dir: str) -> None:
    _LAST_PROJECT_DIR.mkdir(exist_ok=True)
    f = _LAST_PROJECT_DIR / f".last_project_{chat_id}"
    try:
        f.write_text(project_dir, encoding="utf-8")
    except OSError as e:
        log.warning("Could not save last project for %s: %s", chat_id, e)


def get_state(chat_id: int) -> dict:
    if chat_id not in user_state:
        # After restart: force project selection (don't auto-load last project)
        user_state[chat_id] = {
            "project_dir": str(PROJECTS_BASE_DIR),
        }
    return user_state[chat_id]


def _get_instance(project_dir: str) -> ClaudeInstance | None:
    return claude_instances.get(project_dir)


def _get_or_create_instance(project_dir: str) -> ClaudeInstance:
    inst = get_chat_instance(project_dir)
    claude_instances[project_dir] = inst
    return inst


# ── Persistent keyboard ──────────────────────────────────────────────────────

def _main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📊 Status"), KeyboardButton("📋 Tasks")],
            [KeyboardButton("📂 Projects"), KeyboardButton("➕ Add TODO")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Scrivi un messaggio...",
    )


# ── Auth decorator ────────────────────────────────────────────────────────────

def authorized(func):
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_chat.id not in ALLOWED_CHAT_IDS:
            await update.message.reply_text("Non autorizzato.")
            return
        return await func(update, context)
    return wrapper


# ── Helpers ───────────────────────────────────────────────────────────────────

def escape_md(text: str) -> str:
    for ch in r"\*_`[]()":
        text = text.replace(ch, f"\\{ch}")
    return text


async def safe_reply(message, text: str, **kwargs):
    """Send message, fallback to plain text if markdown fails."""
    try:
        await message.reply_text(text, parse_mode=ParseMode.MARKDOWN, **kwargs)
    except Exception:
        await message.reply_text(text, **kwargs)


def _project_selected(state: dict) -> bool:
    return Path(state["project_dir"]) != PROJECTS_BASE_DIR


async def _send_long_message(bot, chat_id: int, text: str, **kwargs):
    """Split and send messages longer than Telegram's 4096 char limit."""
    MAX = 4000
    chunks = []
    while text:
        chunk, text = text[:MAX], text[MAX:]
        # Try to split at a newline
        if text and "\n" in chunk[MAX // 2:]:
            split_at = chunk.rfind("\n", MAX // 2)
            text = chunk[split_at:] + text
            chunk = chunk[:split_at]
        chunks.append(chunk)
    for i, chunk in enumerate(chunks):
        # Pass kwargs (e.g. reply_markup) only on the last chunk
        chunk_kwargs = kwargs if i == len(chunks) - 1 else {}
        try:
            await bot.send_message(chat_id=chat_id, text=chunk, **chunk_kwargs)
        except Exception:
            await bot.send_message(chat_id=chat_id, text=chunk)


class TypingIndicator:
    """Keep Telegram's typing status alive while Claude works (~5s TTL)."""

    def __init__(self, bot, chat_id: int):
        self.bot = bot
        self.chat_id = chat_id
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        await self._send()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if not self._task:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _send(self) -> None:
        try:
            await self.bot.send_chat_action(self.chat_id, ChatAction.TYPING)
        except Exception:
            pass

    async def _loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(4)
                await self._send()
        except asyncio.CancelledError:
            pass


def _new_draft_id() -> int:
    return (int(time.time() * 1000) % 2_000_000_000) or 1


class DraftStreamer:
    """Stream partial Claude output via Telegram sendMessageDraft (Bot API 10+)."""

    def __init__(self, bot, chat_id: int):
        self.bot = bot
        self.chat_id = chat_id
        self.draft_id = _new_draft_id()
        self.enabled = False
        self._last_sent = ""

    async def start(self) -> bool:
        if not DRAFT_STREAMING_ENABLED:
            return False
        if not hasattr(self.bot, "send_message_draft"):
            log.debug("send_message_draft not available in this python-telegram-bot version")
            return False
        try:
            await self.bot.send_message_draft(
                chat_id=self.chat_id,
                draft_id=self.draft_id,
                text="",
            )
            self.enabled = True
            return True
        except Exception as e:
            log.warning("Draft streaming unavailable, falling back to typing: %s", e)
            return False

    async def update(self, raw_text: str) -> None:
        if not self.enabled or not raw_text:
            return
        clean, _ = extract_buttons(raw_text)
        text = clean[:4000]
        if not text or text == self._last_sent:
            return
        try:
            await self.bot.send_message_draft(
                chat_id=self.chat_id,
                draft_id=self.draft_id,
                text=text,
            )
            self._last_sent = text
        except Exception as e:
            log.debug("Draft update failed: %s", e)


async def _claude_call_with_stream(
    bot,
    chat_id: int,
    call: Callable[..., Awaitable[list[dict]]],
    *args,
    **kwargs,
) -> list[dict]:
    """Run a Claude call with draft streaming, falling back to typing indicator."""
    draft = DraftStreamer(bot, chat_id)
    typing = TypingIndicator(bot, chat_id)
    use_draft = await draft.start()
    if not use_draft:
        await typing.start()
    try:
        async def on_partial(text: str) -> None:
            if use_draft:
                await draft.update(text)

        return await call(*args, on_partial=on_partial, **kwargs)
    finally:
        await typing.stop()


async def _track_agent_cost(
    bot, chat_id: int, instance: ClaudeInstance | CursorInstance, cost_before: float,
) -> None:
    """Record Claude API cost and send a daily warning if threshold exceeded."""
    if not isinstance(instance, ClaudeInstance):
        return
    delta = instance.total_cost_usd - cost_before
    if delta <= 0:
        return
    daily_total, should_warn = record_cost(delta)
    if should_warn:
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"⚠️ Costo giornaliero API: ${daily_total:.2f} "
                f"(soglia ${DAILY_COST_WARN_USD:.2f})"
            ),
        )


async def _invoke_claude_session(
    bot,
    chat_id: int,
    instance: ClaudeInstance,
    call: Callable[..., Awaitable[list[dict]]],
    *,
    send_response: bool = True,
) -> list[dict]:
    """Run start/restart with streaming, cost tracking, and optional response delivery."""
    cost_before = instance.total_cost_usd
    events = await _claude_call_with_stream(bot, chat_id, call)
    await _track_agent_cost(bot, chat_id, instance, cost_before)
    if send_response:
        await _send_claude_response(bot, chat_id, events, instance)
    return events


async def _send_to_agent(
    bot,
    chat_id: int,
    instance: ClaudeInstance | CursorInstance,
    text: str,
    *,
    auto_start: bool = True,
) -> list[dict]:
    """Send a message to an agent backend with draft streaming."""
    mark_project_started(instance.project_dir)
    cost_before = instance.total_cost_usd if isinstance(instance, ClaudeInstance) else 0.0

    async def run(*, on_partial: OnPartialCallback | None = None) -> list[dict]:
        if auto_start and isinstance(instance, ClaudeInstance):
            if not instance.session_id and not instance.is_busy:
                await instance.start(on_partial=on_partial)
        return await instance.send_message(text, on_partial=on_partial)

    events = await _claude_call_with_stream(bot, chat_id, run)
    await _track_agent_cost(bot, chat_id, instance, cost_before)
    await _send_agent_response(bot, chat_id, events, instance)
    return events


async def _send_to_claude(
    bot, chat_id: int, instance: ClaudeInstance, text: str,
) -> None:
    """Send a message to the default chat Claude session."""
    events = await _send_to_agent(bot, chat_id, instance, text)
    state = after_agent_response(instance.project_dir, events, instance)
    await _pipeline_post_response(bot, chat_id, instance.project_dir, state)



async def _pipeline_post_response(
    bot, chat_id: int, project_dir: str, state: PipelineState,
) -> None:
    """Send pipeline approval buttons after an agent response."""
    if not state.is_active():
        return

    keyboard = _pipeline_action_keyboard_for_project(state, project_dir)
    if not keyboard:
        return

    hints = {
        PHASE_SPEC_REVIEW: "📄 Spec pronta. Approvi?",
        PHASE_PLAN_REVIEW: "📋 Piano pronto. Avvio build?",
        PHASE_BUILDING: "🔨 Build in corso. Prossimo task, build tutto, o review?",
        PHASE_REVIEWING: "🔍 Review completata?",
        PHASE_DONE: "✅ Pipeline completata.",
    }
    hint = hints.get(state.phase)
    if hint:
        await bot.send_message(chat_id=chat_id, text=hint, reply_markup=keyboard)

    if PIPELINE_AUTO_ADVANCE:
        if state.phase == PHASE_SPEC_REVIEW:
            await _pipeline_approve_spec(bot, chat_id, project_dir)
        elif state.phase == PHASE_PLAN_REVIEW:
            await _pipeline_approve_plan(bot, chat_id, project_dir)


def _pipeline_action_keyboard_for_project(
    state: PipelineState, _project_dir: str,
) -> InlineKeyboardMarkup | None:
    if state.phase == PHASE_SPEC_REVIEW:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Approva spec", callback_data="pipeline:approve_spec"),
            InlineKeyboardButton("✏️ Modifica", callback_data="pipeline:revise_spec"),
        ]])
    if state.phase == PHASE_PLAN_REVIEW:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("▶️ Avvia build", callback_data="pipeline:approve_plan"),
            InlineKeyboardButton("✏️ Modifica piano", callback_data="pipeline:revise_plan"),
        ]])
    if state.phase == PHASE_BUILDING:
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton("▶️ Prossimo task", callback_data="pipeline:build_step"),
                InlineKeyboardButton("⚡ Build tutto", callback_data="pipeline:build_all"),
            ],
            [InlineKeyboardButton("🔍 Review", callback_data="pipeline:start_review")],
        ])
    if state.phase == PHASE_REVIEWING:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Chiudi pipeline", callback_data="pipeline:finish"),
        ]])
    if state.phase == PHASE_DONE:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 Nuova feature", callback_data="pipeline:reset"),
        ]])
    return None


async def _pipeline_approve_spec(bot, chat_id: int, project_dir: str) -> None:
    state = load_state(project_dir)
    state, prompt = approve_spec(state, project_dir)
    planner = planner_for_state(project_dir)
    events = await _send_to_agent(bot, chat_id, planner, prompt, auto_start=True)
    state = after_agent_response(project_dir, events, planner)
    await _pipeline_post_response(bot, chat_id, project_dir, state)


async def _pipeline_approve_plan(bot, chat_id: int, project_dir: str) -> None:
    state = load_state(project_dir)
    state = approve_plan(state, project_dir)
    await bot.send_message(
        chat_id=chat_id,
        text=f"🔨 Build avviato. Task 0/{state.build_total}",
        reply_markup=_pipeline_action_keyboard_for_project(state, project_dir),
    )
    if PIPELINE_AUTO_ADVANCE:
        await _pipeline_build_all(bot, chat_id, project_dir)


async def _pipeline_build_step(
    bot, chat_id: int, project_dir: str, *, auto_review: bool = True,
) -> tuple[bool, int, int]:
    """Run one build task. Returns (can_continue, done, total)."""
    state = load_state(project_dir)
    if not state.plan_path:
        await bot.send_message(chat_id=chat_id, text="Nessun piano approvato. Usa /plan prima.")
        return False, 0, 0

    plan_file = Path(project_dir) / state.plan_path
    done_before, total = count_plan_tasks(plan_file)
    if total == 0:
        await bot.send_message(chat_id=chat_id, text="Il piano non ha task checkbox.")
        return False, 0, 0
    if done_before >= total:
        if auto_review:
            await _pipeline_start_review(bot, chat_id, project_dir)
        return False, done_before, total

    builder = builder_for_state(project_dir)
    if isinstance(builder, ClaudeInstance) and not CursorInstance.is_available():
        await bot.send_message(
            chat_id=chat_id,
            text="ℹ️ Cursor CLI non disponibile — build con Claude (ruolo builder).",
        )

    prompt = start_build_prompt(state)
    events = await _send_to_agent(bot, chat_id, builder, prompt, auto_start=False)
    if any(e.get("type") == "_error" for e in events):
        return False, done_before, total

    state = after_agent_response(project_dir, events, builder)
    done, total = count_plan_tasks(plan_file)
    state.build_task = done
    state.build_total = total
    save_state(project_dir, state)

    if auto_review and (state.phase == PHASE_REVIEWING or (total and done >= total)):
        await _pipeline_start_review(bot, chat_id, project_dir)
        return False, done, total

    await _pipeline_post_response(bot, chat_id, project_dir, state)
    return pending_plan_tasks(plan_file) > 0, done, total


async def _pipeline_build_all(bot, chat_id: int, project_dir: str) -> None:
    """Execute all pending plan tasks sequentially, then run review."""
    state = load_state(project_dir)
    if not state.plan_path:
        await bot.send_message(chat_id=chat_id, text="Nessun piano approvato. Usa /plan prima.")
        return

    if state.phase == PHASE_PLAN_REVIEW:
        state = approve_plan(state, project_dir)
    elif state.phase != PHASE_BUILDING:
        await bot.send_message(
            chat_id=chat_id,
            text=f"Pipeline non in fase build (fase: {state.phase}). Usa /pipeline.",
        )
        return

    plan_file = Path(project_dir) / state.plan_path
    pending = pending_plan_tasks(plan_file)
    if pending == 0:
        done, total = count_plan_tasks(plan_file)
        await bot.send_message(chat_id=chat_id, text=f"✅ Tutti i task completati ({done}/{total}).")
        await _pipeline_start_review(bot, chat_id, project_dir)
        return

    await bot.send_message(
        chat_id=chat_id,
        text=f"⚡ Build automatico: {pending} task in coda (max {BUILD_MAX_CHAIN})...",
    )

    steps = 0
    while steps < BUILD_MAX_CHAIN:
        pending = pending_plan_tasks(plan_file)
        if pending == 0:
            break

        done, total = count_plan_tasks(plan_file)
        await bot.send_message(
            chat_id=chat_id,
            text=f"▶️ Task {done + 1}/{total}...",
        )

        can_continue, done, total = await _pipeline_build_step(
            bot, chat_id, project_dir, auto_review=False,
        )
        steps += 1
        if not can_continue:
            break

    state = load_state(project_dir)
    done, total = count_plan_tasks(plan_file)
    state.build_task = done
    state.build_total = total
    save_state(project_dir, state)

    if total and done >= total:
        await bot.send_message(chat_id=chat_id, text=f"✅ Build completato ({done}/{total}). Avvio review...")
        await _pipeline_start_review(bot, chat_id, project_dir)
    elif steps >= BUILD_MAX_CHAIN and pending_plan_tasks(plan_file) > 0:
        await bot.send_message(
            chat_id=chat_id,
            text=f"⏸️ Limite raggiunto ({BUILD_MAX_CHAIN} task). "
                 f"Progresso: {done}/{total}. Usa /build all per continuare.",
            reply_markup=_pipeline_action_keyboard_for_project(state, project_dir),
        )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=f"⏸️ Build in pausa: {done}/{total} task.",
            reply_markup=_pipeline_action_keyboard_for_project(state, project_dir),
        )


async def _pipeline_start_review(bot, chat_id: int, project_dir: str) -> None:
    state = load_state(project_dir)
    state, prompt = start_review_phase(state, project_dir)
    reviewer = reviewer_for_state(project_dir)
    events = await _send_to_agent(bot, chat_id, reviewer, prompt, auto_start=True)
    state = after_agent_response(project_dir, events, reviewer)
    await _pipeline_post_response(bot, chat_id, project_dir, state)


async def _route_pipeline_message(
    bot, chat_id: int, project_dir: str, text: str,
) -> bool:
    """Route message to the correct pipeline agent. Returns True if handled."""
    pipeline = load_state(project_dir)
    if not pipeline.is_active():
        return False

    if pipeline.uses_planner():
        planner = planner_for_state(project_dir)
        events = await _send_to_agent(bot, chat_id, planner, text, auto_start=True)
        state = after_agent_response(project_dir, events, planner)
        await _pipeline_post_response(bot, chat_id, project_dir, state)
        return True

    if pipeline.phase == PHASE_BUILDING:
        await bot.send_message(
            chat_id=chat_id,
            text="Pipeline in build. Usa /build, /build all, o i pulsanti sotto.",
            reply_markup=_pipeline_action_keyboard_for_project(pipeline, project_dir),
        )
        return True

    if pipeline.phase == PHASE_REVIEWING:
        reviewer = reviewer_for_state(project_dir)
        events = await _send_to_agent(bot, chat_id, reviewer, text, auto_start=True)
        state = after_agent_response(project_dir, events, reviewer)
        await _pipeline_post_response(bot, chat_id, project_dir, state)
        return True

    return False


# ── Voice ─────────────────────────────────────────────────────────────────────

async def transcribe_voice(file_path: str) -> str:
    from openai import OpenAI
    client = OpenAI()
    with open(file_path, "rb") as f:
        result = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: client.audio.transcriptions.create(
                model="whisper-1", file=f, language=WHISPER_LANGUAGE,
            ),
        )
    return result.text.strip()


# ── TODO.md parsing (kept from v1 for /todos) ────────────────────────────────

def _parse_todo_items(project_dir: str) -> dict | None:
    todo_path = Path(project_dir) / "TODO.md"
    if not todo_path.exists():
        return None

    content = todo_path.read_text(encoding="utf-8")
    pending = []
    for match in re.finditer(r"^- \[ \] (.+)", content, re.MULTILINE):
        parts = [p.strip() for p in match.group(1).split("|")]
        text = parts[0]
        prio = parts[-1].lower().split()[0] if len(parts) >= 2 else "medium"
        if prio not in ("high", "medium", "low"):
            prio = "medium"
        pending.append({"text": text, "priority": prio})

    _prio_order = {"high": 0, "medium": 1, "low": 2}
    pending.sort(key=lambda t: _prio_order.get(t["priority"], 3))

    completed = []
    for match in re.finditer(r"^- \[x\] (.+)", content, re.MULTILINE | re.IGNORECASE):
        parts = [p.strip() for p in match.group(1).split("|")]
        text = parts[0]
        date_match = re.search(r"\((\d{4}-\d{2}-\d{2})\)", match.group(1))
        date = date_match.group(1) if date_match else ""
        completed.append({"text": text, "date": date})

    return {"project_name": Path(project_dir).name, "pending": pending, "completed": completed}


_PRIO_ICONS = {"high": "🔴", "medium": "🟡", "low": "🟢"}


def _build_todos_page(data: dict, section: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    if section == "pending":
        items = data["pending"]
        title = f"📋 *{data['project_name']}* — Da fare"
    else:
        items = data["completed"]
        title = f"✅ *{data['project_name']}* — Completati"

    PAGE_SIZE = 15
    total_pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    page_items = items[start:start + PAGE_SIZE]

    lines = [title]
    if total_pages > 1:
        lines[0] += f" ({page + 1}/{total_pages})"
    lines.append(f"📌 {len(data['pending'])} da fare | ✅ {len(data['completed'])} completati")
    lines.append("")

    if not page_items:
        lines.append("Nessun task.")
    elif section == "pending":
        for it in page_items:
            icon = _PRIO_ICONS.get(it["priority"], "⚪")
            lines.append(f"{icon} {escape_md(it['text'])}")
    else:
        for it in page_items:
            date_str = f" ({it['date']})" if it.get("date") else ""
            lines.append(f"✅ {escape_md(it['text'])}{date_str}")

    # Navigation buttons
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"todos_{section}:{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"todos_{section}:{page + 1}"))

    other = "completed" if section == "pending" else "pending"
    other_label = "✅ Completati" if other == "completed" else "📋 Da fare"
    rows = []
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(other_label, callback_data=f"todos_{other}:0")])

    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ── Claude output → Telegram ─────────────────────────────────────────────────

def _build_button_markup(buttons: list[str]) -> InlineKeyboardMarkup:
    keyboard_rows = []
    row = []
    for label in buttons:
        btn_id = uuid.uuid4().hex[:8]
        row.append(InlineKeyboardButton(label, callback_data=f"btn:{btn_id}:{label[:40]}"))
        if len(row) == 2:
            keyboard_rows.append(row)
            row = []
    if row:
        keyboard_rows.append(row)
    return InlineKeyboardMarkup(keyboard_rows)


async def _deliver_message(bot, chat_id: int, text: str, buttons: list[str]) -> None:
    """Send a single Claude message (text + optional buttons) to Telegram."""
    if buttons:
        await _send_long_message(bot, chat_id, text, reply_markup=_build_button_markup(buttons))
    else:
        await _send_long_message(bot, chat_id, text)


async def _send_agent_response(
    bot, chat_id: int, events: list[dict],
    instance: ClaudeInstance | CursorInstance,
):
    """Parse agent events and send response to Telegram."""
    text = extract_text_from_events(events)
    if not text:
        return

    if isinstance(instance, ClaudeInstance):
        task_start, task_done = extract_task_markers(text)
        if task_start:
            instance.current_task = task_start
        if task_done:
            instance.current_task = ""

    clean_text, buttons = extract_buttons(text)

    user_state_entry = get_state(chat_id)
    if user_state_entry.get("project_dir") != instance.project_dir:
        project_name = Path(instance.project_dir).name
        clean_text = f"📂 {project_name}:\n\n{clean_text}"

    await _deliver_message(bot, chat_id, clean_text, buttons)


async def _send_claude_response(
    bot, chat_id: int, events: list[dict], instance: ClaudeInstance,
):
    """Backward-compatible alias."""
    await _send_agent_response(bot, chat_id, events, instance)


# ── Command handlers ──────────────────────────────────────────────────────────

@authorized
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = get_state(update.effective_chat.id)
    text = (
        "🤖 *TeleClaudeBot v2*\n\n"
        "Seleziona un progetto con /projects, poi scrivi messaggi "
        "per comunicare con Claude.\n\n"
        "Comandi: /projects /status /todos /mode /restart /deploy\n"
        "Pipeline: /idea /pipeline /plan /build /review"
    )
    await safe_reply(update.message, text, reply_markup=_main_keyboard())


@authorized
async def cmd_projects(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _show_project_list(update.message, update.effective_chat.id)


def _build_project_buttons(chat_id: int) -> InlineKeyboardMarkup | None:
    if not PROJECTS_BASE_DIR.exists():
        return None

    dirs = sorted(d.name for d in PROJECTS_BASE_DIR.iterdir()
                  if d.is_dir() and not d.name.startswith("."))
    if not dirs:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("➕ Nuovo progetto", callback_data="newproj:start")]]
        )

    state = get_state(chat_id)
    current = Path(state["project_dir"]).name

    buttons = []
    row = []
    for d in dirs:
        full_path = str(PROJECTS_BASE_DIR / d)
        instance = _get_instance(full_path)
        if d == current:
            label = f"✅ {d}"
        elif instance and instance.session_id:
            label = f"🟢 {d}"
        else:
            label = d
        row.append(InlineKeyboardButton(label, callback_data=f"proj:{d}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.append([InlineKeyboardButton("➕ Nuovo progetto", callback_data="newproj:start")])

    return InlineKeyboardMarkup(buttons)


async def _show_project_list(message, chat_id: int):
    markup = _build_project_buttons(chat_id)
    if markup is None:
        await message.reply_text("Cartella progetti non trovata.")
        return
    await message.reply_text("Seleziona un progetto:", reply_markup=markup)


async def _show_project_list_via_bot(bot, chat_id: int):
    markup = _build_project_buttons(chat_id)
    if markup is None:
        await bot.send_message(chat_id=chat_id, text="Cartella progetti non trovata.")
        return
    await bot.send_message(chat_id=chat_id, text="Seleziona un progetto:",
                           reply_markup=markup)


def _build_status_panel(project_dir: str) -> tuple[str, InlineKeyboardMarkup]:
    """Build the unified status panel (text + keyboard) for a project."""
    project_name = Path(project_dir).name
    instance = _get_instance(project_dir)

    lines = [f"📂 *{project_name}*"]

    if instance and instance.session_id:
        status_emoji = {"idle": "🟢", "working": "⚙️", "starting": "🔄"}.get(instance.status, "🔵")
        lines.append(f"{status_emoji} Claude: {instance.status}")
        if instance.current_task:
            lines.append(f"📌 {instance.current_task}")
        lines.append(f"💰 ${instance.total_cost_usd:.4f}")
        lines.append(f"🔧 Mode: {instance.mode}")
    elif is_project_stopped(project_dir):
        lines.append("⏹ Claude fermato")
    else:
        lines.append("⚫ Claude non attivo")

    data = _parse_todo_items(project_dir)
    if data:
        prio_counts = {"high": 0, "medium": 0, "low": 0}
        for t in data["pending"]:
            p = t.get("priority", "medium")
            if p in prio_counts:
                prio_counts[p] += 1
        parts = [f"{_PRIO_ICONS[k]}{v}" for k, v in prio_counts.items() if v]
        prio_str = " ".join(parts) if parts else "0"
        lines.append(f"📋 {len(data['pending'])} da fare ({prio_str}) | ✅ {len(data['completed'])}")

    pipeline = load_state(project_dir)
    if pipeline.is_active():
        lines.append(f"🔄 Pipeline: {pipeline.phase} ({pipeline.feature})")

    if has_deploy_skill(project_dir):
        lines.append("🚀 Deploy skill disponibile")

    rows = []
    if instance and instance.session_id:
        rows.append([
            InlineKeyboardButton("⏹ Ferma Claude", callback_data="ctl:stop"),
            InlineKeyboardButton("🔄 Restart", callback_data="ctl:restart"),
        ])
    else:
        rows.append([InlineKeyboardButton("▶️ Avvia Claude", callback_data="ctl:start")])

    mode = instance.mode if instance else "auto"
    if mode == "auto":
        rows.append([InlineKeyboardButton("👤 Switch to Manual", callback_data="ctl:mode_manual")])
    else:
        rows.append([InlineKeyboardButton("🤖 Switch to Auto", callback_data="ctl:mode_auto")])

    if has_deploy_skill(project_dir):
        rows.append([InlineKeyboardButton("🚀 Deploy", callback_data="ctl:deploy")])

    other_active = [
        (pd, inst) for pd, inst in claude_instances.items()
        if pd != project_dir and inst.session_id
    ]
    if other_active:
        lines.append("\n*Altre istanze attive:*")
        for pd, inst in other_active:
            pname = Path(pd).name
            s_emoji = {"idle": "🟢", "working": "⚙️", "starting": "🔄"}.get(inst.status, "🔵")
            lines.append(f"{s_emoji} {pname}")
            rows.append([
                InlineKeyboardButton(
                    f"⏹ Ferma {pname}",
                    callback_data=f"ctl:stop:{pname}",
                ),
            ])

    return "\n".join(lines), InlineKeyboardMarkup(rows)


@authorized
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = get_state(chat_id)

    if not _project_selected(state):
        await _show_project_list(update.message, chat_id)
        return

    text, keyboard = _build_status_panel(state["project_dir"])
    await safe_reply(update.message, text, reply_markup=keyboard)


@authorized
async def cmd_todos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = get_state(update.effective_chat.id)
    if not _project_selected(state):
        await _show_project_list(update.message, update.effective_chat.id)
        return

    data = _parse_todo_items(state["project_dir"])
    if data is None:
        await update.message.reply_text("Nessun TODO.md trovato.")
        return

    text, keyboard = _build_todos_page(data, "pending", 0)
    await safe_reply(update.message, text, reply_markup=keyboard)


@authorized
async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = get_state(update.effective_chat.id)
    if not _project_selected(state):
        await _show_project_list(update.message, update.effective_chat.id)
        return

    project_dir = state["project_dir"]
    instance = _get_or_create_instance(project_dir)
    args = (context.args[0].lower() if context.args else "").strip()

    if args in ("auto", "manual"):
        new_mode = args
    else:
        new_mode = "manual" if instance.mode == "auto" else "auto"

    instance.set_mode(new_mode)
    emoji = "🤖" if new_mode == "auto" else "👤"
    await safe_reply(update.message,
        f"{emoji} Mode: *{new_mode}* per {escape_md(Path(project_dir).name)}")


@authorized
async def cmd_restart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = get_state(update.effective_chat.id)
    if not _project_selected(state):
        await _show_project_list(update.message, update.effective_chat.id)
        return

    project_dir = state["project_dir"]
    instance = _get_or_create_instance(project_dir)
    await update.message.reply_text("🔄 Riavvio Claude...")

    await _invoke_claude_session(
        context.bot, update.effective_chat.id, instance, instance.restart,
    )


@authorized
async def cmd_deploy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = get_state(chat_id)
    if not _project_selected(state):
        await _show_project_list(update.message, chat_id)
        return

    project_dir = state["project_dir"]
    if not has_deploy_skill(project_dir):
        await update.message.reply_text(
            "Nessuno skill deploy trovato.\n"
            "Crea `.claude/commands/deploy.md` nel progetto per abilitare il deploy."
        )
        return

    await update.message.reply_text("🚀 Avvio deploy...")
    instance = _get_or_create_instance(project_dir)
    await _send_to_claude(context.bot, chat_id, instance, build_deploy_prompt())


@authorized
async def cmd_restart_bot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔄 Riavvio bot...")
    # Stop all Claude instances
    for inst in claude_instances.values():
        inst.stop()
    subprocess.Popen(
        [sys.executable, "-c",
         "import time,os,sys;time.sleep(2);os.execv(sys.argv[1],sys.argv[1:])",
         sys.executable] + sys.argv,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True,
    )
    sys.exit(0)


# ── Pipeline commands (Superpowers: spec → plan → build → review) ─────────────

@authorized
async def cmd_idea(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = get_state(chat_id)
    if not _project_selected(state):
        await _show_project_list(update.message, chat_id)
        return

    idea = " ".join(context.args).strip() if context.args else ""
    if not idea:
        await update.message.reply_text("Uso: /idea <descrizione della feature>")
        return

    project_dir = state["project_dir"]
    start_idea(project_dir, idea)
    planner = planner_for_state(project_dir)
    events = await _send_to_agent(
        context.bot, chat_id, planner, brainstorm_prompt(idea), auto_start=True,
    )
    pl = after_agent_response(project_dir, events, planner)
    await _pipeline_post_response(context.bot, chat_id, project_dir, pl)


@authorized
async def cmd_pipeline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = get_state(chat_id)
    if not _project_selected(state):
        await _show_project_list(update.message, chat_id)
        return

    project_dir = state["project_dir"]
    if context.args and context.args[0].lower() == "reset":
        reset_pipeline(project_dir)
        await update.message.reply_text("🔄 Pipeline resettata.")
        return

    pl = load_state(project_dir)
    text = format_status(pl, project_dir)
    keyboard = _pipeline_action_keyboard_for_project(pl, project_dir)
    await safe_reply(update.message, text, reply_markup=keyboard)


@authorized
async def cmd_plan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = get_state(chat_id)
    if not _project_selected(state):
        await _show_project_list(update.message, chat_id)
        return

    project_dir = state["project_dir"]
    pl = load_state(project_dir)
    if pl.phase == PHASE_SPEC_REVIEW:
        await _pipeline_approve_spec(context.bot, chat_id, project_dir)
        return
    if pl.phase in (PHASE_PLANNING, PHASE_BRAINSTORMING):
        planner = planner_for_state(project_dir)
        spec = pl.spec_path or pl.feature
        events = await _send_to_agent(
            context.bot, chat_id, planner,
            PLAN_PROMPT.format(spec_path=spec), auto_start=True,
        )
        pl = after_agent_response(project_dir, events, planner)
        await _pipeline_post_response(context.bot, chat_id, project_dir, pl)
        return

    await update.message.reply_text(
        f"Fase attuale: {pl.phase}. Avvia con /idea o controlla con /pipeline."
    )


@authorized
async def cmd_build(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = get_state(chat_id)
    if not _project_selected(state):
        await _show_project_list(update.message, chat_id)
        return

    project_dir = state["project_dir"]
    arg = (context.args[0].lower() if context.args else "").strip()
    if arg == "all":
        await _pipeline_build_all(context.bot, chat_id, project_dir)
    else:
        await _pipeline_build_step(context.bot, chat_id, project_dir)


@authorized
async def cmd_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = get_state(chat_id)
    if not _project_selected(state):
        await _show_project_list(update.message, chat_id)
        return
    await _pipeline_start_review(context.bot, chat_id, state["project_dir"])


async def handle_pipeline_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return

    state = get_state(chat_id)
    if not _project_selected(state):
        return

    project_dir = state["project_dir"]
    action = query.data.split(":", 1)[1]

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    if action == "approve_spec":
        await query.message.reply_text("✅ Spec approvata — genero il piano...")
        await _pipeline_approve_spec(context.bot, chat_id, project_dir)
    elif action == "revise_spec":
        revise_spec(load_state(project_dir), project_dir)
        await query.message.reply_text("✏️ Scrivi cosa modificare nella spec.")
    elif action == "approve_plan":
        await query.message.reply_text("▶️ Avvio build con Composer...")
        await _pipeline_approve_plan(context.bot, chat_id, project_dir)
    elif action == "revise_plan":
        pl, prompt = revise_plan(load_state(project_dir), project_dir)
        planner = planner_for_state(project_dir)
        events = await _send_to_agent(context.bot, chat_id, planner, prompt, auto_start=True)
        pl = after_agent_response(project_dir, events, planner)
        await _pipeline_post_response(context.bot, chat_id, project_dir, pl)
    elif action == "build_step":
        await _pipeline_build_step(context.bot, chat_id, project_dir)
    elif action == "build_all":
        await query.message.reply_text("⚡ Avvio build automatico...")
        await _pipeline_build_all(context.bot, chat_id, project_dir)
    elif action == "start_review":
        await _pipeline_start_review(context.bot, chat_id, project_dir)
    elif action == "finish":
        pl = load_state(project_dir)
        pl.phase = PHASE_DONE
        save_state(project_dir, pl)
        await query.message.reply_text("✅ Pipeline chiusa.")
    elif action == "reset":
        reset_pipeline(project_dir)
        await query.message.reply_text("🔄 Pipeline resettata. Usa /idea per una nuova feature.")


# ── Callback handlers ────────────────────────────────────────────────────────

async def handle_project_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return

    name = query.data.split(":", 1)[1]
    target = resolve_project_dir(name, PROJECTS_BASE_DIR)

    if target is None:
        await query.edit_message_text(f"Progetto non trovato: {name}")
        return

    state = get_state(chat_id)
    state["project_dir"] = str(target)
    _save_last_project(chat_id, str(target))

    instance = _get_instance(str(target))
    needs_start = (
        not (instance and instance.session_id)
        and not is_project_stopped(str(target))
    )
    if needs_start:
        instance = _get_or_create_instance(str(target))

    text, keyboard = _build_status_panel(str(target))
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
    except Exception:
        await query.edit_message_text(text, reply_markup=keyboard)
    await query.message.reply_text(f"Progetto: {name}", reply_markup=_main_keyboard())

    if needs_start:
        await _invoke_claude_session(context.bot, chat_id, instance, instance.start)


async def handle_control_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return

    state = get_state(chat_id)
    if not _project_selected(state):
        await query.edit_message_text("Seleziona prima un progetto.")
        return

    project_dir = state["project_dir"]
    # action may be "stop:<project_dir>" for cross-project stop
    parts = query.data.split(":", 2)
    action = parts[1]

    if action == "start":
        instance = _get_instance(project_dir)
        if instance and instance.is_busy:
            await query.edit_message_text("⏳ Claude è già in fase di avvio...")
            return
        mark_project_started(project_dir)
        instance = _get_or_create_instance(project_dir)
        events = await _invoke_claude_session(
            context.bot, chat_id, instance, instance.start, send_response=False,
        )
        text, keyboard = _build_status_panel(project_dir)
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        except Exception:
            await query.edit_message_text(text, reply_markup=keyboard)
        await _send_claude_response(context.bot, chat_id, events, instance)

    elif action == "stop":
        if len(parts) > 2:
            resolved = resolve_project_dir(parts[2], PROJECTS_BASE_DIR)
            if resolved is None:
                await query.edit_message_text(f"Progetto non trovato: {parts[2]}")
                return
            target_dir = str(resolved)
        else:
            target_dir = project_dir
        mark_project_stopped(target_dir)
        instance = _get_instance(target_dir)
        if instance and instance.session_id:
            instance.stop()
            instance.session_id = None
            await query.edit_message_text(f"⏹ Claude fermato per {Path(target_dir).name}")
        else:
            await query.edit_message_text(f"⏹ Claude fermato per {Path(target_dir).name}")

    elif action == "restart":
        mark_project_started(project_dir)
        instance = _get_or_create_instance(project_dir)
        events = await _invoke_claude_session(
            context.bot, chat_id, instance, instance.restart, send_response=False,
        )
        text, keyboard = _build_status_panel(project_dir)
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        except Exception:
            await query.edit_message_text(text, reply_markup=keyboard)
        await _send_claude_response(context.bot, chat_id, events, instance)

    elif action == "deploy":
        if not has_deploy_skill(project_dir):
            await query.edit_message_text(
                "Nessuno skill deploy.\nCrea `.claude/commands/deploy.md` nel progetto."
            )
            return
        await query.edit_message_text("🚀 Avvio deploy...")
        instance = _get_or_create_instance(project_dir)
        await _send_to_claude(context.bot, chat_id, instance, build_deploy_prompt())

    elif action == "mode_auto":
        instance = _get_or_create_instance(project_dir)
        instance.set_mode("auto")
        await query.edit_message_text(f"🤖 Mode: auto per {Path(project_dir).name}")

    elif action == "mode_manual":
        instance = _get_or_create_instance(project_dir)
        instance.set_mode("manual")
        await query.edit_message_text(f"👤 Mode: manual per {Path(project_dir).name}")


async def handle_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle custom buttons from Claude responses."""
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return

    # callback_data format: "btn:<id>:<label>"
    parts = query.data.split(":", 2)
    if len(parts) < 3:
        return
    label = parts[2]

    state = get_state(chat_id)
    if not _project_selected(state):
        return

    # Mark button as selected in the original message (plain text, no markdown)
    original_text = query.message.text or ""
    try:
        await query.edit_message_text(
            original_text + f"\n\n✅ Selezionato: {label}",
            reply_markup=None,
        )
    except Exception:
        pass

    # Send choice to Claude
    project_dir = state["project_dir"]
    instance = _get_or_create_instance(project_dir)
    await _send_to_claude(context.bot, chat_id, instance, label)


async def handle_todos_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return

    state = get_state(chat_id)
    if not _project_selected(state):
        return

    # Parse "todos_pending:0" or "todos_completed:2"
    _, rest = query.data.split("_", 1)
    section, page_str = rest.rsplit(":", 1)
    page = int(page_str)

    data = _parse_todo_items(state["project_dir"])
    if data is None:
        await query.edit_message_text("Nessun TODO.md trovato.")
        return

    text, keyboard = _build_todos_page(data, section, page)
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
    except Exception:
        await query.edit_message_text(text, reply_markup=keyboard)


async def handle_newproject_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return

    state = get_state(chat_id)
    state["creating_project"] = True
    await query.edit_message_text("Inserisci il nome del nuovo progetto:")


# ── Message handlers ──────────────────────────────────────────────────────────

@authorized
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if not text:
        return

    chat_id = update.effective_chat.id
    state = get_state(chat_id)

    state.pop("pending_voice", None)

    # Handle new project creation flow
    if state.get("creating_project"):
        state.pop("creating_project")
        name = sanitize_new_project_name(text)
        if not name:
            await update.message.reply_text("Nome non valido. Usa solo lettere, numeri, trattini e underscore.")
            return
        target = PROJECTS_BASE_DIR / name
        if target.exists():
            await update.message.reply_text(f"Esiste già un progetto '{name}'.")
        else:
            target.mkdir(parents=True)
            scaffold_superpowers(target)
            await update.message.reply_text(f"✅ Progetto '{name}' creato.")
        await _show_project_list(update.message, chat_id)
        return

    # Handle keyboard buttons
    if text == "📊 Status":
        return await cmd_status(update, context)
    if text == "📋 Tasks":
        return await cmd_todos(update, context)
    if text == "📂 Projects":
        return await cmd_projects(update, context)
    if text == "➕ Add TODO":
        if not _project_selected(state):
            await _show_project_list(update.message, chat_id)
            return
        instance = _get_or_create_instance(state["project_dir"])
        await _send_to_claude(context.bot, chat_id, instance, "/todo")
        return

    # Force project selection
    if not _project_selected(state):
        await _show_project_list(update.message, chat_id)
        return

    project_dir = state["project_dir"]
    if await _route_pipeline_message(context.bot, chat_id, project_dir, text):
        return

    instance = _get_or_create_instance(project_dir)
    await _send_to_claude(context.bot, chat_id, instance, text)


@authorized
async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = get_state(chat_id)

    if not _project_selected(state):
        await update.message.reply_text("Seleziona prima un progetto con /projects")
        await _show_project_list(update.message, chat_id)
        return

    voice = update.message.voice or update.message.audio
    if not voice:
        return

    file = await context.bot.get_file(voice.file_id)
    tmp_path = f"/tmp/voice_{uuid.uuid4().hex[:8]}.ogg"
    await file.download_to_drive(tmp_path)

    try:
        typing = TypingIndicator(context.bot, chat_id)
        await typing.start()
        try:
            transcript = await transcribe_voice(tmp_path)
        finally:
            await typing.stop()

        if not transcript:
            await update.message.reply_text("❌ Trascrizione fallita")
            return

        state["pending_voice"] = {
            "transcript": transcript,
            "project_dir": state["project_dir"],
        }

        preview = escape_md(transcript)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Conferma", callback_data="voice:confirm"),
            InlineKeyboardButton("❌ Annulla", callback_data="voice:cancel"),
        ]])
        try:
            await update.message.reply_text(
                f"🎤 _{preview}_\n\nConfermi l'invio a Claude?",
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=keyboard,
            )
        except Exception:
            await update.message.reply_text(
                f"🎤 {transcript}\n\nConfermi l'invio a Claude?",
                reply_markup=keyboard,
            )

    except Exception as e:
        log.exception("Error handling voice")
        await update.message.reply_text("❌ Errore durante la trascrizione. Riprova.")
    finally:
        Path(tmp_path).unlink(missing_ok=True)


@authorized
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc:
        return

    state = get_state(update.effective_chat.id)
    if not _project_selected(state):
        await update.message.reply_text("Seleziona prima un progetto.")
        return

    project_dir = Path(state["project_dir"])
    allowed, reason = validate_upload(doc.file_name, doc.file_size)
    if not allowed:
        await update.message.reply_text(f"❌ {reason}")
        return

    file = await context.bot.get_file(doc.file_id)
    dest = (project_dir / doc.file_name).resolve()

    if not dest.is_relative_to(project_dir.resolve()):
        await update.message.reply_text("❌ Nome file non valido.")
        return

    await file.download_to_drive(str(dest))
    await update.message.reply_text(f"📎 Salvato: `{dest.name}`", parse_mode=ParseMode.MARKDOWN)

    # Notify Claude about the file
    instance = _get_instance(str(project_dir))
    if instance and instance.session_id:
        await _send_to_claude(
            context.bot, update.effective_chat.id, instance,
            f"L'utente ha caricato il file: {dest.name}",
        )


async def handle_voice_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return

    action = query.data.split(":", 1)[1]
    state = get_state(chat_id)
    pending = state.pop("pending_voice", None)
    if not pending:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await query.message.reply_text("Nessuna trascrizione in attesa.")
        return

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    if action == "cancel":
        await query.message.reply_text("❌ Messaggio vocale annullato.")
        return

    transcript = pending["transcript"]
    project_dir = pending["project_dir"]
    instance = _get_or_create_instance(project_dir)
    await query.message.reply_text(f"🎤 Invio a Claude: {transcript[:200]}")
    await _send_to_claude(
        context.bot, chat_id, instance,
        f"[Messaggio vocale trascritto]: {transcript}",
    )


# ── Error handler ─────────────────────────────────────────────────────────────

_error_rate_limit: dict[str, float] = {}


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    error = context.error
    error_key = type(error).__name__
    now = time.time()

    log.error("Unhandled exception", exc_info=error)

    if _error_rate_limit.get(error_key, 0) > now - 60:
        return
    _error_rate_limit[error_key] = now

    for chat_id in ALLOWED_CHAT_IDS:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ Errore interno del bot. Controlla i log.",
            )
        except Exception:
            pass


def _shutdown_agents() -> None:
    """Stop all Claude/Cursor subprocesses on bot exit."""
    stop_all_instances()
    for inst in claude_instances.values():
        inst.stop()
    log.info("All agent instances stopped")


# ── Main ──────────────────────────────────────────────────────────────────────

async def post_shutdown(_application: Application):
    _shutdown_agents()

async def post_init(application: Application):
    commands = [
        BotCommand("start", "Aiuto"),
        BotCommand("projects", "Lista progetti"),
        BotCommand("status", "Stato Claude"),
        BotCommand("todos", "Lista TODO"),
        BotCommand("mode", "Toggle auto/manual"),
        BotCommand("restart", "Riavvia Claude"),
        BotCommand("idea", "Nuova feature (pipeline)"),
        BotCommand("pipeline", "Stato pipeline"),
        BotCommand("plan", "Genera piano"),
        BotCommand("build", "Esegui task (Composer)"),
        BotCommand("review", "Code review"),
        BotCommand("deploy", "Deploy progetto"),
    ]
    await application.bot.set_my_commands(commands)

    now = datetime.now().strftime("%H:%M")
    for chat_id in ALLOWED_CHAT_IDS:
        try:
            await application.bot.send_message(
                chat_id=chat_id,
                text=f"🤖 Bot avviato ({now})\nSeleziona un progetto per iniziare:",
                reply_markup=_main_keyboard(),
            )
            await _show_project_list_via_bot(application.bot, chat_id)
        except Exception as e:
            log.warning("Failed to send startup notification to %s: %s", chat_id, e)


def main():
    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .concurrent_updates(True)
        .connect_timeout(10.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .pool_timeout(10.0)
        .build()
    )

    # Commands
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("projects", cmd_projects))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("todos", cmd_todos))
    app.add_handler(CommandHandler("mode", cmd_mode))
    app.add_handler(CommandHandler("restart", cmd_restart))
    app.add_handler(CommandHandler("restart_bot", cmd_restart_bot))
    app.add_handler(CommandHandler("idea", cmd_idea))
    app.add_handler(CommandHandler("pipeline", cmd_pipeline))
    app.add_handler(CommandHandler("plan", cmd_plan))
    app.add_handler(CommandHandler("build", cmd_build))
    app.add_handler(CommandHandler("review", cmd_review))
    app.add_handler(CommandHandler("deploy", cmd_deploy))

    # Messages
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))

    # Callbacks
    app.add_handler(CallbackQueryHandler(handle_project_callback, pattern=r"^proj:"))
    app.add_handler(CallbackQueryHandler(handle_control_callback, pattern=r"^ctl:"))
    app.add_handler(CallbackQueryHandler(handle_button_callback, pattern=r"^btn:"))
    app.add_handler(CallbackQueryHandler(handle_todos_callback, pattern=r"^todos_"))
    app.add_handler(CallbackQueryHandler(handle_pipeline_callback, pattern=r"^pipeline:"))
    app.add_handler(CallbackQueryHandler(handle_voice_callback, pattern=r"^voice:"))
    app.add_handler(CallbackQueryHandler(handle_newproject_callback, pattern=r"^newproj:"))

    # Error handler
    app.add_error_handler(error_handler)

    log.info("Bot v2 starting. PID=%s, Allowed chats: %s", os.getpid(), ALLOWED_CHAT_IDS)
    app.run_polling(
        poll_interval=1.0,
        timeout=30,
        bootstrap_retries=5,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
