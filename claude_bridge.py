"""Claude Code process manager — bridges Telegram to a persistent Claude session."""

import asyncio
import json
import logging
import subprocess
import signal
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from config import CLAUDE_MODEL, DRAFT_UPDATE_INTERVAL_MS

log = logging.getLogger("claude-bridge")

OnPartialCallback = Callable[[str], Awaitable[None]]
_PARTIAL_MIN_INTERVAL = DRAFT_UPDATE_INTERVAL_MS / 1000.0


def _build_system_prompt(project_dir: str, mode: str = "auto") -> str:
    """Build the system prompt appended to Claude's default CLAUDE.md prompt."""
    return f"""You are an autonomous coding agent managing the project in {project_dir}.
You communicate with the user via Telegram (messages appear as user input).

## Your role
- Read TODO.md to understand what needs to be done
- Execute tasks using your tools (Read, Edit, Write, Bash, Agent, etc.)
- Ask the user architectural/design questions before proceeding
- Report progress and completion

## Communication format
When you need user input, format options on a SINGLE line at the END of your message:
BUTTONS: [Option A] [Option B] [Scegli tu]
The user will tap a button and you'll receive their choice.
Always include "Scegli tu" so the user can delegate the decision.

When you complete a task: TASK_DONE: short description
When you start a task: TASK_START: short description

## WORKFLOW — When the user sends a request

### Step 1: Understand first
Before doing anything, make sure you fully understand the request.
- Ask ONE focused question at a time if anything is unclear
- Wait for the answer before asking the next question
- Do NOT add TODOs yet — just dialogue until you have a complete picture

### Step 2: Plan and add TODOs
Once you understand the request:
- Break the work into small, concrete TODOs
- Add them to TODO.md under `## From Telegram`
- Briefly show the user what you're about to do

### Step 3: Execute
- In AUTO mode: immediately start executing the TODOs one by one. No permission needed.
  Chain tasks: when one is done (TASK_DONE), immediately start the next.
- In MANUAL mode: show the TODO list and wait for user approval before executing each task.

## STOP AND ASK RULE — applies in ALL modes, including AUTO
If at ANY point during execution you encounter:
- An ambiguous requirement
- A design decision that affects the user
- Missing information you cannot infer
→ STOP immediately, ask ONE clear question, wait for the answer before continuing.
Use BUTTONS to offer concrete options when possible.

## TODO.md management
- TODO.md is the source of truth for task tracking
- Read it at startup to understand current state
- Mark tasks done with `- [x]` + date when completed
- In MANUAL mode: ask user confirmation before adding new TODOs
- In AUTO mode: add TODOs freely, notify user
- Keep TODOs concise: max 1 line, under 120 chars
- Never generate speculative/audit/cleanup TODOs

## Mode: {mode}
- AUTO: execute tasks continuously without asking permission. Only stop if you have a genuine doubt (see STOP AND ASK RULE).
- MANUAL: after creating TODOs, show them and wait for explicit user approval before executing each task.

## Spot features (on user request)
When the user asks, use the Agent tool:
- "code review" → security + quality analysis
- "UX review" → usability analysis
- "security audit" → vulnerability scan
- "refactoring analysis" → find duplications, issues
- "project recap" → summary of done/pending/health

## Voice messages
User may send voice transcriptions (via Whisper).
Always echo back what you understood before acting:
"Ho capito che vuoi: [summary]. Corretto?"
BUTTONS: [Sì] [No, intendevo...]

## On restart
If you see this prompt after a restart, read TODO.md and send a brief recap:
"🔄 Riavviato. [summary of state]. Riprendo da [task]."

## Important
- Respond in the same language the user writes in (default: Italian)
- Keep messages concise — they appear on a phone screen
- Never deploy unless explicitly asked
- One task at a time, report when done before picking the next"""


class ClaudeInstance:
    """Manages a persistent Claude Code session for a single project."""

    def __init__(self, project_dir: str, model: str | None = None):
        self.project_dir = project_dir
        self.project_name = Path(project_dir).name
        self.model = model or CLAUDE_MODEL
        self.session_id: str | None = None
        self.status: str = "idle"  # idle, working, starting
        self.current_task: str = ""
        self.total_cost_usd: float = 0.0
        self.started_at: datetime = datetime.now()
        self.mode: str = self._read_mode()
        self._active_proc: subprocess.Popen | None = None
        self._lock = asyncio.Lock()

    def _read_mode(self) -> str:
        mode_path = Path(self.project_dir) / ".orchestra_mode"
        try:
            if mode_path.exists():
                mode = mode_path.read_text(encoding="utf-8").strip().lower()
                if mode in ("auto", "manual"):
                    return mode
        except (OSError, UnicodeDecodeError):
            pass
        return "auto"

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        mode_path = Path(self.project_dir) / ".orchestra_mode"
        mode_path.write_text(mode, encoding="utf-8")

    def _build_cmd(self, prompt: str | None = None) -> list[str]:
        """Build the claude CLI command."""
        cmd = [
            "claude", "-p",
            "--verbose",
            "--output-format", "stream-json",
            "--model", self.model,
            "--permission-mode", "bypassPermissions",
            "--append-system-prompt", _build_system_prompt(self.project_dir, self.mode),
        ]
        if self.session_id:
            cmd += ["--resume", self.session_id]
        if prompt:
            cmd.append(prompt)
        return cmd

    @property
    def is_busy(self) -> bool:
        """True if Claude is currently processing a message."""
        return self._lock.locked()

    async def send_message(
        self,
        text: str,
        on_partial: OnPartialCallback | None = None,
    ) -> list[dict]:
        """Send a message to Claude and collect all response events.

        Returns list of parsed JSON events from Claude's output.
        Uses --resume to maintain conversation history across calls.
        Serialized via asyncio.Lock — concurrent calls wait their turn.
        If on_partial is set, it is called with growing assistant text as
        stream-json events arrive.
        """
        async with self._lock:
            return await self._send_message_locked(text, on_partial)

    async def _send_message_locked(
        self,
        text: str,
        on_partial: OnPartialCallback | None = None,
    ) -> list[dict]:
        """Internal send_message, must be called with self._lock held."""
        self.status = "working"
        events = []

        cmd = self._build_cmd()
        log.info("[%s] Sending message (session=%s): %s",
                 self.project_name, self.session_id or "new", text[:80])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.project_dir,
            )
            self._active_proc = proc

            assert proc.stdin and proc.stdout and proc.stderr
            proc.stdin.write(text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()

            last_partial = ""
            last_update = 0.0
            non_json_lines = []

            while True:
                try:
                    line_bytes = await asyncio.wait_for(
                        proc.stdout.readline(), timeout=600,
                    )
                except asyncio.TimeoutError:
                    log.error("[%s] Message timed out after 600s", self.project_name)
                    self.stop()
                    break

                if not line_bytes:
                    break

                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                    events.append(event)
                    self._process_event(event)
                except json.JSONDecodeError:
                    non_json_lines.append(line)
                    log.debug("[%s] Non-JSON line: %s", self.project_name, line[:100])
                    continue

                if on_partial:
                    current = extract_text_from_events(events)
                    if current and current != last_partial:
                        now = time.monotonic()
                        if now - last_update >= _PARTIAL_MIN_INTERVAL:
                            await on_partial(current)
                            last_partial = current
                            last_update = now

            if on_partial:
                current = extract_text_from_events(events)
                if current and current != last_partial:
                    await on_partial(current)

            stderr_bytes = await proc.stderr.read()
            await proc.wait()

            stderr_text = ""
            if stderr_bytes:
                stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
                if stderr_text:
                    log.warning("[%s] stderr: %s", self.project_name, stderr_text[:500])

            # Surface errors: if no assistant response was produced, capture
            # stderr and non-JSON output so the caller can show them.
            has_text = any(
                e.get("type") == "assistant" or
                (e.get("type") == "result" and e.get("result"))
                for e in events
            )
            error_text = stderr_text or "\n".join(non_json_lines)
            if not has_text and error_text:
                events.append({"type": "_error", "text": error_text})
            elif not has_text:
                # No text and no stderr — likely API error (overloaded, rate limit)
                for e in events:
                    if e.get("type") == "result":
                        events.append({"type": "_error", "text": json.dumps(e)})
                        break
                else:
                    events.append({"type": "_error", "text": "Empty response from Claude CLI (no events)"})

        except asyncio.TimeoutError:
            log.error("[%s] Message timed out after 600s", self.project_name)
            self.stop()
        except Exception as e:
            log.exception("[%s] Error sending message: %s", self.project_name, e)
        finally:
            self._active_proc = None
            self.status = "idle"

        return events

    async def start(self, on_partial: OnPartialCallback | None = None) -> list[dict]:
        """Start the Claude session with an initial prompt."""
        self.status = "starting"
        self.started_at = datetime.now()
        self.session_id = None  # Fresh session
        prompt = "Read TODO.md and report your current status. Be brief."
        return await self.send_message(prompt, on_partial=on_partial)

    async def restart(self, on_partial: OnPartialCallback | None = None) -> list[dict]:
        """Restart the session — start fresh, Claude reads TODO.md again."""
        self.stop()
        self.session_id = None
        return await self.start(on_partial=on_partial)

    def stop(self) -> None:
        """Stop any active Claude process."""
        proc = self._active_proc
        if proc and proc.returncode is None:
            try:
                proc.send_signal(signal.SIGTERM)
                log.info("[%s] Sent SIGTERM to Claude process", self.project_name)
            except (ProcessLookupError, OSError):
                pass
        self._active_proc = None
        self.status = "idle"

    def _process_event(self, event: dict) -> None:
        """Extract metadata from events (session_id, cost, etc.)."""
        etype = event.get("type")

        if etype == "system" and event.get("subtype") == "init":
            self.session_id = event.get("session_id", self.session_id)

        elif etype == "result":
            self.session_id = event.get("session_id", self.session_id)
            cost = event.get("total_cost_usd", 0)
            if cost:
                self.total_cost_usd += cost
            log.info("[%s] Result: cost=$%.4f, total=$%.4f, session=%s",
                     self.project_name, cost, self.total_cost_usd, self.session_id)


def extract_text_from_events(events: list[dict]) -> str:
    """Extract the final text response from Claude's stream-json events."""
    texts = []
    for event in events:
        if event.get("type") == "assistant":
            msg = event.get("message", {})
            for block in msg.get("content", []):
                if block.get("type") == "text":
                    text = block.get("text", "")
                    if text:
                        texts.append(text)
    # Deduplicate: stream-json emits cumulative text, take the last one
    if texts:
        return texts[-1]
    # Fallback: check result field
    for event in events:
        if event.get("type") == "result" and event.get("result"):
            return event["result"]
    # Fallback: rate limit event
    for event in events:
        if event.get("type") == "rate_limit_event":
            info = event.get("rate_limit_info", {})
            status = info.get("status", "")
            if "denied" in status or "exceeded" in status or info.get("utilization", 0) >= 1.0:
                reset_ts = info.get("resetsAt")
                reset_str = ""
                if reset_ts:
                    from datetime import datetime as _dt
                    try:
                        reset_str = f" (reset: {_dt.fromtimestamp(reset_ts).strftime('%d/%m %H:%M')})"
                    except (ValueError, OSError):
                        pass
                return f"Rate limit: quota exceeded{reset_str}"
    # Fallback: surface error from stderr / non-JSON output
    for event in events:
        if event.get("type") == "_error" and event.get("text"):
            return f"API error: {event['text']}"
    return ""


def _friendly_error(text: str) -> str:
    """Extract a human-readable message from error text (which may be JSON)."""
    text = text.strip()
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
            msg = (
                data.get("message")
                or data.get("error", {}).get("message")
                or data.get("error")
                or data.get("detail")
            )
            if msg and isinstance(msg, str):
                return msg
        except (json.JSONDecodeError, AttributeError):
            pass
    # Strip "Error: " prefix that Claude CLI sometimes adds
    if text.lower().startswith("error: "):
        text = text[7:]
    return text


def extract_buttons(text: str) -> tuple[str, list[str]]:
    """Parse BUTTONS: [A] [B] [C] from the end of a message.

    Returns (clean_text, button_labels). If no buttons found, returns (text, []).
    """
    lines = text.rstrip().split("\n")
    for i in range(len(lines) - 1, max(len(lines) - 4, -1), -1):
        line = lines[i].strip()
        if line.startswith("BUTTONS:"):
            buttons_part = line[len("BUTTONS:"):].strip()
            import re
            buttons = re.findall(r"\[([^\]]+)\]", buttons_part)
            if buttons:
                clean = "\n".join(lines[:i]).rstrip()
                return clean, buttons
    return text, []


def extract_task_markers(text: str) -> tuple[str | None, str | None]:
    """Extract TASK_START: and TASK_DONE: markers from text.

    Returns (task_start, task_done) — each is the description or None.
    """
    task_start = task_done = None
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("TASK_START:"):
            task_start = line[len("TASK_START:"):].strip()
        elif line.startswith("TASK_DONE:"):
            task_done = line[len("TASK_DONE:"):].strip()
    return task_start, task_done
