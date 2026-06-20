# CLAUDE.md — TeleClaudeBot

## Project overview

**TeleClaudeBot v2** is a thin Telegram bridge to persistent Claude Code CLI sessions. Users select a project on mobile, chat with Claude, manage TODOs, run deploy, and optionally use the Superpowers pipeline (spec → plan → build → review).

There is no separate `orchestra.py` process — Claude sessions run inside `bot.py` via `claude_bridge.py`.

## Stack

- **Python 3.11+** with `python-telegram-bot` v22.6+
- **OpenAI API** (Whisper) for voice transcription
- **Claude Code CLI** (`claude -p --resume`) for persistent sessions
- **Cursor CLI** (`agent -p`, optional) for Composer builds in the pipeline
- **Environment**: WSL2 on Windows, machine accessible via Tailscale

## File structure

```
teleclaudebot/
├── CLAUDE.md              # This file
├── TODO.md                # Development tasks for the bot itself
├── bot.py                 # Telegram Bot — main entry point
├── claude_bridge.py       # ClaudeInstance — persistent Claude sessions
├── cursor_bridge.py       # CursorInstance — Composer builder (optional)
├── pipeline.py            # Pipeline state machine (.teleclaude/pipeline.json)
├── pipeline_runner.py     # Phase orchestration and prompts
├── agent_prompts.py         # System prompts per role
├── agent_registry.py        # Instance registry (project + role)
├── deploy.py                # Deploy skill runner
├── cost_tracker.py          # Daily API cost warnings
├── project_scaffold.py      # Scaffold docs/superpowers/ for new projects
├── config.py                # Centralized env configuration
├── requirements.txt
├── .env.example
└── claude-telegram-bot.service  # Systemd unit (optional)
```

## Development setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with Telegram token, chat ID and OpenAI API key
```

## Testing

```bash
python -m pytest test_pipeline.py test_deploy_cost.py -q
```

Manual:
1. Start the bot: `python bot.py`
2. Send a message on Telegram to chat with Claude
3. Test voice: send a voice message, confirm transcription
4. Test pipeline: `/idea <feature>` → approve spec/plan → `/build`
5. Test deploy: create `.claude/commands/deploy.md` in a project, run `/deploy`

## .env configuration

- `TELEGRAM_BOT_TOKEN` — From @BotFather
- `ALLOWED_CHAT_IDS` — Telegram chat IDs (comma-separated)
- `PROJECTS_BASE_DIR` — Base directory for projects
- `OPENAI_API_KEY` — Whisper transcription
- `WHISPER_LANGUAGE` — Default `it`
- `CLAUDE_MODEL` — Default `opus`
- `DAILY_COST_WARN_USD` — Daily cost warning threshold (default `5.0`)
- `DRAFT_STREAMING_ENABLED` — Telegram draft streaming (default `true`)
- `CURSOR_MODEL` — Composer model for builds (default `composer-2.5`)
- `PIPELINE_AUTO_ADVANCE` — Auto-advance after approvals (default `false`)
- `BUILD_MAX_CHAIN` — Max tasks per `/build all` (default `50`)

## Code conventions

- All code and comments in English
- User-facing Telegram messages in Italian (hardcoded in bot.py)
- Logging with the `logging` module (no print)
- Async wherever possible
- Every bot handler must have the `@authorized` decorator

## Telegram Bot (bot.py)

### Commands

- `/start` — Help
- `/projects` — Project list
- `/status` — Status panel with controls
- `/todos` — Paginated TODO list
- `/mode [auto|manual]` — Execution mode (stored in `.orchestra_mode`)
- `/restart` — Restart Claude session
- `/deploy` — Run `.claude/commands/deploy.md` if present
- `/idea <text>` — Start Superpowers pipeline
- `/pipeline` — Pipeline status (`reset` to clear)
- `/plan` — Generate or approve plan
- `/build [all]` — Execute build tasks
- `/review` — Code review phase

### Main flow

```
Telegram User
    │
    ├─ Text → ClaudeInstance.send_message() (persistent --resume session)
    ├─ Voice → Whisper API → confirm → send to Claude
    ├─ File → saved to project_dir
    ├─ /deploy → deploy skill via Claude
    └─ /idea → Superpowers pipeline (planner → builder → reviewer)
```

### Streaming

- `DraftStreamer` uses `sendMessageDraft` when available
- Falls back to `TypingIndicator` (sendChatAction every 4s)
- `claude_bridge.py` parses stream-json line by line with `on_partial` callback

## Superpowers pipeline

Phases: `idle → brainstorming → spec_review → planning → plan_review → building → reviewing → done`

| Role | Backend | Purpose |
|------|---------|---------|
| default | ClaudeInstance | Chat, TODO execution |
| planner | ClaudeInstance | Spec + plan (docs only) |
| builder | CursorInstance or ClaudeInstance | Implement plan tasks |
| reviewer | ClaudeInstance | Read-only code review |

State persisted in `.teleclaude/pipeline.json`. Artifacts in `docs/superpowers/{specs,plans,reviews}/`.

Builder fallback: if `agent` CLI is not installed, pipeline build uses `ClaudeInstance(role="builder")`.

## Deploy

If project has `.claude/commands/deploy.md`:
- `/deploy` command or status panel button
- Sends prompt to chat Claude session to run `/deploy` skill

## Cost tracking

`cost_tracker.py` accumulates daily API cost from Claude `result` events. When total exceeds `DAILY_COST_WARN_USD`, sends one Telegram warning per day.

## TODO.md format (for managed projects)

```markdown
## Section

- [ ] Task description | dev | high
- [x] Completed task | dev | high (2026-04-03)
```

## Important technical notes

- Claude sessions use `--resume` for conversation continuity across messages
- `--output-format stream-json` for streaming responses
- 600s timeout per Claude/Cursor call
- Telegram 4096-char limit; bot splits at 4000
- Per-user state in memory (lost on restart)
- Stopped projects tracked in memory (`_stopped_projects`)
- Startup checks (`startup_checks.py`) validate `claude` CLI and `PROJECTS_BASE_DIR` before polling
- Project paths validated via `project_utils.resolve_project_dir()` (blocks `..` traversal)
- Voice messages require Confirm/Cancel before sending to Claude
- Upload limits via `upload_policy.py` (size + blocked extensions)
- Graceful shutdown stops all agent subprocesses (`post_shutdown` + `stop_all_instances`)
- Logs written to `LOG_DIR` (default `./logs`), not `/tmp`

## Known issues

- On WSL2 systemd may not be unavailable; use tmux
- Cursor CLI optional — pipeline build falls back to Claude
- If Claude Code is not in systemd PATH, specify full path in ExecStart
