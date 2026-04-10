#!/usr/bin/env python3
"""TeleClaudeBot v2 — Thin Telegram bridge to persistent Claude Code sessions."""

import asyncio
import collections
import functools
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import uuid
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
    WHISPER_LANGUAGE, BOT_DIR, ADMIN_CHAT_ID,
)
from claude_bridge import (
    ClaudeInstance, extract_text_from_events, extract_buttons, extract_task_markers,
)

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
_file_handler = RotatingFileHandler(
    "/tmp/bot.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8",
)
_file_handler.setFormatter(logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
logging.getLogger().addHandler(_file_handler)
log = logging.getLogger("claude-bot")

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

# Messages from non-active projects, buffered until user switches to that project
# key: (chat_id, project_dir) → list of (text, buttons_list)
_buffered_messages: dict[tuple, list] = collections.defaultdict(list)

# Projects where Claude was intentionally stopped — persisted in BOT_DIR
_STOPPED_PROJECTS_FILE = BOT_DIR / ".stopped_projects"


def _load_stopped_projects() -> set[str]:
    try:
        if _STOPPED_PROJECTS_FILE.exists():
            return {
                line.strip() for line in
                _STOPPED_PROJECTS_FILE.read_text(encoding="utf-8").splitlines()
                if line.strip()
            }
    except (OSError, UnicodeDecodeError):
        pass
    return set()


def _save_stopped_projects() -> None:
    try:
        _STOPPED_PROJECTS_FILE.write_text(
            "\n".join(sorted(_stopped_projects)) + "\n",
            encoding="utf-8",
        )
    except OSError as e:
        log.warning("Could not save stopped projects: %s", e)


def mark_project_stopped(project_dir: str) -> None:
    _stopped_projects.add(project_dir)
    _save_stopped_projects()


def mark_project_started(project_dir: str) -> None:
    _stopped_projects.discard(project_dir)
    _save_stopped_projects()


def is_project_stopped(project_dir: str) -> bool:
    return project_dir in _stopped_projects


_stopped_projects = _load_stopped_projects()


def _load_last_project(chat_id: int) -> str:
    f = _LAST_PROJECT_DIR / f".last_project_{chat_id}"
    try:
        saved = f.read_text(encoding="utf-8").strip()
        if saved and Path(saved).is_dir():
            return saved
    except (OSError, UnicodeDecodeError):
        pass
    return str(PROJECTS_BASE_DIR)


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
    if project_dir not in claude_instances:
        claude_instances[project_dir] = ClaudeInstance(project_dir)
    return claude_instances[project_dir]


# ── Auto-task loop ────────────────────────────────────────────────────────────

_HUMAN_VALIDATION_KEYWORDS = (
    "validazione umana", "controllo umano", "test umano",
    "human validation", "manual test",
)
_AUTO_TASK_INTERVAL = 300  # fallback check interval (5 min) — active chaining is immediate


def _get_executable_todos(project_dir: str) -> list[dict]:
    """Return pending TODOs that don't require human validation."""
    data = _parse_todo_items(project_dir)
    if not data:
        return []
    return [
        t for t in data["pending"]
        if not any(kw in t["text"].lower() for kw in _HUMAN_VALIDATION_KEYWORDS)
    ]


def _response_has_question(events: list[dict]) -> bool:
    """Return True if Claude's response contains BUTTONS: (i.e. Claude is asking user something)."""
    text = extract_text_from_events(events)
    _, buttons = extract_buttons(text)
    return bool(buttons)


async def _run_auto_task_loop(bot, chat_id: int, state: dict, instance) -> None:
    """Execute tasks continuously in AUTO mode until no tasks remain or Claude asks a question."""
    _EXEC_PROMPT = (
        "Check TODO.md and execute the next pending task. "
        "Skip any tasks that require human validation, manual testing, or user input. "
        "When done, mark it with [x] and briefly report what you did."
    )
    while True:
        if instance.is_busy:
            break
        todos = _get_executable_todos(instance.project_dir)
        if not todos:
            break
        log.info("[autotask] Auto-chaining next task for %s", Path(instance.project_dir).name)
        events = await instance.send_message(_EXEC_PROMPT)
        await _send_claude_response(bot, chat_id, events, instance)
        # Stop on error/empty responses (API overloaded, rate limit, etc.)
        if any(e.get("type") == "_error" for e in events):
            log.warning("[autotask] Error response, stopping auto-chain for %s",
                        Path(instance.project_dir).name)
            break
        # If Claude asked a question, stop chaining — user must reply first
        if _response_has_question(events):
            log.info("[autotask] Claude asked a question, pausing auto-chain")
            break


async def _auto_task_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fallback periodic job: trigger auto-chain if there are pending tasks and Claude is idle."""
    for chat_id in ALLOWED_CHAT_IDS:
        state = get_state(chat_id)
        if not _project_selected(state):
            continue

        project_dir = state["project_dir"]

        if is_project_stopped(project_dir):
            continue

        instance = claude_instances.get(project_dir)
        if not instance or instance.is_busy:
            continue

        if state.get("autotask_awaiting_confirm"):
            continue

        if not _get_executable_todos(project_dir):
            continue

        if instance.mode == "auto":
            log.info("[autotask] Fallback check: starting auto-chain for %s", Path(project_dir).name)
            await _run_auto_task_loop(context.bot, chat_id, state, instance)
        # manual mode: do nothing — user must explicitly trigger via button


async def handle_autotask_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle manual mode task approval buttons."""
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return

    state = get_state(chat_id)
    state["autotask_awaiting_confirm"] = False
    action = query.data.split(":")[1]

    if action == "pause":
        await query.edit_message_text("⏸️ In pausa.")
        return

    # action == "continue" — user approved next task
    await query.edit_message_text("▶️ Procedo...")
    if not _project_selected(state):
        return

    project_dir = state["project_dir"]
    instance = _get_or_create_instance(project_dir)
    todos = _get_executable_todos(project_dir)
    if not todos:
        await context.bot.send_message(chat_id=chat_id, text="✅ Nessun task rimasto.")
        return

    prompt = (
        "Execute the next pending task from TODO.md. "
        "Skip tasks requiring human validation. Mark it done when complete."
    )
    events = await instance.send_message(prompt)
    await _send_claude_response(context.bot, chat_id, events, instance)

    # After task: ask for next approval if more tasks remain
    remaining = _get_executable_todos(project_dir)
    if remaining:
        state["autotask_awaiting_confirm"] = True
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ Fatto. Procedo con il prossimo? ({len(remaining)} rimasti)",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("▶️ Sì, procedi", callback_data="autotask:continue"),
                InlineKeyboardButton("⏸️ Pausa", callback_data="autotask:pause"),
            ]]),
        )
    else:
        await context.bot.send_message(chat_id=chat_id, text="✅ Tutti i task completati!")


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


async def _flush_buffered_messages(bot, chat_id: int, project_dir: str) -> None:
    """Deliver any buffered messages for a project when the user switches to it."""
    key = (chat_id, project_dir)
    messages = _buffered_messages.pop(key, [])
    if not messages:
        return
    project_name = Path(project_dir).name
    await bot.send_message(
        chat_id=chat_id,
        text=f"📬 {len(messages)} messaggio/i in attesa da *{project_name}*:",
        parse_mode=ParseMode.MARKDOWN,
    )
    for text, buttons in messages:
        await _deliver_message(bot, chat_id, text, buttons)


async def _send_claude_response(bot, chat_id: int, events: list[dict], instance: ClaudeInstance):
    """Parse Claude events and send response to Telegram.

    If the instance's project is not the user's active project, the message is
    buffered and delivered the next time the user switches to that project.
    """
    text = extract_text_from_events(events)
    if not text:
        return

    # Extract task markers
    task_start, task_done = extract_task_markers(text)
    if task_start:
        instance.current_task = task_start
    if task_done:
        instance.current_task = ""

    clean_text, buttons = extract_buttons(text)

    # Filter: only deliver if this instance is the user's active project
    state = get_state(chat_id)
    if state.get("project_dir") != instance.project_dir:
        _buffered_messages[(chat_id, instance.project_dir)].append((clean_text, buttons))
        log.info("[filter] Buffered message from %s (active: %s)",
                 Path(instance.project_dir).name,
                 Path(state.get("project_dir", "")).name)
        return

    await _deliver_message(bot, chat_id, clean_text, buttons)


# ── Command handlers ──────────────────────────────────────────────────────────

@authorized
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = get_state(update.effective_chat.id)
    text = (
        "🤖 *TeleClaudeBot v2*\n\n"
        "Seleziona un progetto con /projects, poi scrivi messaggi "
        "per comunicare con Claude.\n\n"
        "Comandi: /projects /status /todos /mode /restart"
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

    rows = []
    if instance and instance.session_id:
        rows.append([
            InlineKeyboardButton("⏹ Ferma Claude", callback_data=f"ctl:stop:{project_dir}"),
            InlineKeyboardButton("🔄 Restart", callback_data="ctl:restart"),
        ])
    else:
        rows.append([InlineKeyboardButton("▶️ Avvia Claude", callback_data="ctl:start")])

    mode = instance.mode if instance else "auto"
    if mode == "auto":
        rows.append([InlineKeyboardButton("👤 Switch to Manual", callback_data="ctl:mode_manual")])
    else:
        rows.append([InlineKeyboardButton("🤖 Switch to Auto", callback_data="ctl:mode_auto")])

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
            rows.append([InlineKeyboardButton(f"⏹ Ferma {pname}", callback_data=f"ctl:stop:{pd}")])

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

    events = await instance.restart()
    await _send_claude_response(
        context.bot, update.effective_chat.id, events, instance)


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


# ── Callback handlers ────────────────────────────────────────────────────────

async def handle_project_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return

    name = query.data.split(":", 1)[1]
    target = PROJECTS_BASE_DIR / name

    if not target.is_dir():
        await query.edit_message_text(f"Progetto non trovato: {name}")
        return

    state = get_state(chat_id)
    state["project_dir"] = str(target)
    _save_last_project(chat_id, str(target))

    # Deliver any messages that arrived while user was on another project
    await _flush_buffered_messages(context.bot, chat_id, str(target))

    # Show unified status panel; only auto-start if not intentionally stopped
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
        events = await instance.start()
        await _send_claude_response(context.bot, chat_id, events, instance)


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
        await query.edit_message_text("▶️ Avvio Claude...")
        events = await instance.start()
        await _send_claude_response(context.bot, chat_id, events, instance)

    elif action == "stop":
        # Support ctl:stop:<project_dir> for cross-project stops
        target_dir = parts[2] if len(parts) > 2 else project_dir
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
        await query.edit_message_text("🔄 Riavvio Claude...")
        events = await instance.restart()
        await _send_claude_response(context.bot, chat_id, events, instance)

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
    if instance.is_busy:
        status_msg = await context.bot.send_message(
            chat_id=chat_id, text="✓ In coda, Claude sta lavorando...")
    else:
        status_msg = await context.bot.send_message(chat_id=chat_id, text="⏳ Elaboro...")
    events = await instance.send_message(label)
    try:
        await status_msg.delete()
    except Exception:
        pass
    await _send_claude_response(context.bot, chat_id, events, instance)

    # In AUTO mode: if Claude didn't ask another question, start executing any pending tasks
    if instance.mode == "auto" and not _response_has_question(events):
        todos = _get_executable_todos(project_dir)
        if todos:
            await _run_auto_task_loop(context.bot, chat_id, state, instance)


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

    # Handle new project creation flow
    if state.get("creating_project"):
        state.pop("creating_project")
        name = text.strip().replace("/", "_").replace(" ", "_")
        if not name:
            await update.message.reply_text("Nome non valido.")
            return
        target = PROJECTS_BASE_DIR / name
        if target.exists():
            await update.message.reply_text(f"Esiste già un progetto '{name}'.")
        else:
            target.mkdir(parents=True)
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
        project_dir = state["project_dir"]
        mark_project_started(project_dir)
        instance = _get_or_create_instance(project_dir)
        if not instance.session_id and not instance.is_busy:
            await instance.start()
        status_msg = await update.message.reply_text("📝 Avvio raccolta TODO...")
        events = await instance.send_message("/todo")
        try:
            await status_msg.delete()
        except Exception:
            pass
        await _send_claude_response(context.bot, chat_id, events, instance)
        return

    # Force project selection
    if not _project_selected(state):
        await _show_project_list(update.message, chat_id)
        return

    # Send to Claude
    project_dir = state["project_dir"]
    mark_project_started(project_dir)
    instance = _get_or_create_instance(project_dir)

    # Show typing indicator with queue awareness
    if instance.is_busy:
        q = instance.queued_count
        queue_info = f" (+{q} in coda)" if q else ""
        status_msg = await update.message.reply_text(
            f"✓ Ricevuto — Claude sta lavorando, in coda{queue_info}...")
    else:
        status_msg = await update.message.reply_text("✓ Ricevuto")

    # Auto-start session if needed
    if not instance.session_id and not instance.is_busy:
        await status_msg.edit_text("🔄 Avvio Claude...")
        await instance.start()

    if not instance.is_busy:
        try:
            await status_msg.edit_text("⏳ Elaboro...")
        except Exception:
            pass

    events = await instance.send_message(text)

    try:
        await status_msg.delete()
    except Exception:
        pass

    await _send_claude_response(context.bot, chat_id, events, instance)

    # In AUTO mode: if Claude didn't ask a question and there are pending tasks, start executing
    if instance.mode == "auto" and not _response_has_question(events):
        todos = _get_executable_todos(project_dir)
        if todos:
            await _run_auto_task_loop(context.bot, chat_id, state, instance)


@authorized
async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = get_state(chat_id)

    if not _project_selected(state):
        await update.message.reply_text("Seleziona prima un progetto con /projects")
        await _show_project_list(update.message, chat_id)
        return

    await update.message.chat.send_action(ChatAction.TYPING)

    voice = update.message.voice or update.message.audio
    if not voice:
        return

    file = await context.bot.get_file(voice.file_id)
    tmp_path = f"/tmp/voice_{uuid.uuid4().hex[:8]}.ogg"
    await file.download_to_drive(tmp_path)

    try:
        project_dir = state["project_dir"]
        mark_project_started(project_dir)

        status_msg = await update.message.reply_text("🎤 Trascrivo...")
        transcript = await transcribe_voice(tmp_path)

        if not transcript:
            await status_msg.edit_text("❌ Trascrizione fallita")
            return

        instance = _get_or_create_instance(project_dir)

        if not instance.session_id and not instance.is_busy:
            await instance.start()

        if instance.is_busy:
            try:
                await status_msg.edit_text(
                    f"🎤 _{escape_md(transcript)}_\n\n✓ In coda, Claude sta lavorando...",
                    parse_mode=ParseMode.MARKDOWN)
            except Exception:
                await status_msg.edit_text(f"🎤 {transcript}\n\n✓ In coda...")
        else:
            try:
                await status_msg.edit_text(f"🎤 _{escape_md(transcript)}_\n\n⏳ Elaboro...",
                                           parse_mode=ParseMode.MARKDOWN)
            except Exception:
                await status_msg.edit_text(f"🎤 {transcript}\n\n⏳ Elaboro...")
        events = await instance.send_message(f"[Messaggio vocale trascritto]: {transcript}")

        try:
            await status_msg.delete()
        except Exception:
            pass

        await _send_claude_response(context.bot, chat_id, events, instance)

        # In AUTO mode: if Claude didn't ask a question and there are pending tasks, start executing
        if instance.mode == "auto" and not _response_has_question(events):
            todos = _get_executable_todos(instance.project_dir)
            if todos:
                await _run_auto_task_loop(context.bot, chat_id, state, instance)

    except Exception as e:
        log.exception("Error handling voice")
        await update.message.reply_text(f"❌ Errore voice: {e}")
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
        events = await instance.send_message(
            f"L'utente ha caricato il file: {dest.name}")
        await _send_claude_response(
            context.bot, update.effective_chat.id, events, instance)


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
                text=f"⚠️ Errore: {type(error).__name__}: {str(error)[:200]}",
            )
        except Exception:
            pass


# ── Main ──────────────────────────────────────────────────────────────────────

async def post_init(application: Application):
    commands = [
        BotCommand("start", "Aiuto"),
        BotCommand("projects", "Lista progetti"),
        BotCommand("status", "Stato Claude"),
        BotCommand("todos", "Lista TODO"),
        BotCommand("mode", "Toggle auto/manual"),
        BotCommand("restart", "Riavvia Claude"),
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

    # Messages
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))

    # Callbacks
    app.add_handler(CallbackQueryHandler(handle_project_callback, pattern=r"^proj:"))
    app.add_handler(CallbackQueryHandler(handle_control_callback, pattern=r"^ctl:"))
    app.add_handler(CallbackQueryHandler(handle_button_callback, pattern=r"^btn:"))
    app.add_handler(CallbackQueryHandler(handle_todos_callback, pattern=r"^todos_"))
    app.add_handler(CallbackQueryHandler(handle_autotask_callback, pattern=r"^autotask:"))
    app.add_handler(CallbackQueryHandler(handle_newproject_callback, pattern=r"^newproj:"))

    # Auto-task loop
    app.job_queue.run_repeating(_auto_task_job, interval=_AUTO_TASK_INTERVAL, first=120)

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
