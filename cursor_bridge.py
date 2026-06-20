"""Cursor Composer process manager — builder backend for the Superpowers pipeline."""

import asyncio
import json
import logging
import shutil
import signal
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from agent_prompts import build_system_prompt
from claude_bridge import OnPartialCallback, extract_text_from_events
from config import CURSOR_MODEL, DRAFT_UPDATE_INTERVAL_MS

log = logging.getLogger("cursor-bridge")

_PARTIAL_MIN_INTERVAL = DRAFT_UPDATE_INTERVAL_MS / 1000.0


class CursorInstance:
    """Manages Cursor CLI (Composer) sessions for building from approved plans."""

    def __init__(self, project_dir: str, model: str | None = None):
        self.project_dir = project_dir
        self.project_name = Path(project_dir).name
        self.model = model or CURSOR_MODEL
        self.status: str = "idle"
        self.current_task: str = ""
        self.started_at: datetime = datetime.now()
        self._active_proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    @staticmethod
    def is_available() -> bool:
        return shutil.which("agent") is not None

    def _build_cmd(self, prompt: str) -> list[str]:
        return [
            "agent", "-p",
            "--force",
            "--output-format", "stream-json",
            "--model", self.model,
            "--append-system-prompt", build_system_prompt(self.project_dir, "builder"),
            prompt,
        ]

    @property
    def is_busy(self) -> bool:
        return self._lock.locked()

    async def send_message(
        self,
        text: str,
        on_partial: OnPartialCallback | None = None,
    ) -> list[dict]:
        async with self._lock:
            return await self._send_message_locked(text, on_partial)

    async def _send_message_locked(
        self,
        text: str,
        on_partial: OnPartialCallback | None = None,
    ) -> list[dict]:
        if not self.is_available():
            return [{"type": "_error", "text": "Cursor CLI (`agent`) not found. Install from https://cursor.com/docs/cli/headless"}]

        self.status = "working"
        events: list[dict] = []
        cmd = self._build_cmd(text)
        log.info("[%s] Cursor build: %s", self.project_name, text[:80])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.project_dir,
            )
            self._active_proc = proc

            last_partial = ""
            last_update = 0.0
            non_json_lines: list[str] = []

            assert proc.stdout and proc.stderr
            while True:
                try:
                    line_bytes = await asyncio.wait_for(proc.stdout.readline(), timeout=600)
                except asyncio.TimeoutError:
                    log.error("[%s] Cursor build timed out", self.project_name)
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
                except json.JSONDecodeError:
                    non_json_lines.append(line)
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

            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip() if stderr_bytes else ""
            if stderr_text:
                log.warning("[%s] Cursor stderr: %s", self.project_name, stderr_text[:500])

            has_text = any(
                e.get("type") == "assistant" or (e.get("type") == "result" and e.get("result"))
                for e in events
            )
            error_text = stderr_text or "\n".join(non_json_lines)
            if not has_text and error_text:
                events.append({"type": "_error", "text": error_text})
            elif not has_text:
                events.append({"type": "_error", "text": "Empty response from Cursor CLI"})

        except Exception as e:
            log.exception("[%s] Cursor error: %s", self.project_name, e)
            events.append({"type": "_error", "text": str(e)})
        finally:
            self._active_proc = None
            self.status = "idle"

        return events

    def stop(self) -> None:
        proc = self._active_proc
        if proc and proc.returncode is None:
            try:
                proc.send_signal(signal.SIGTERM)
            except (ProcessLookupError, OSError):
                pass
        self._active_proc = None
        self.status = "idle"
