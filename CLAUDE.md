# CLAUDE.md — TeleClaudeBot

## Project overview

Two-component system for managing projects from mobile. The **Telegram Bot** lets you select a project, view and add TODOs, transcribe voice messages, and chat with Claude. **Orchestra** is a standalone script that reads TODO.md, executes tasks via Claude Code CLI, and communicates with the user through chat_history.md.

## Stack

- **Python 3.11+** with `python-telegram-bot` v21+
- **OpenAI API** (Whisper) for voice transcription
- **Claude Code CLI** (`claude -p`) as Orchestra backend
- **Environment**: WSL2 on Windows, machine accessible via Tailscale

## File structure

```
teleclaudebot/
├── CLAUDE.md              # This file
├── TODO.md                # Development tasks for the bot itself
├── bot.py                 # Telegram Bot — mobile interface
├── orchestra.py           # Orchestra — task execution loop via Claude CLI
├── chat_history.py        # Shared module — append-only chat history per project
├── i18n.py                # Internationalization module — loads translations from locales/
├── locales/               # Translation files (en.json, it.json)
├── requirements.txt       # Python dependencies
├── .env.example           # Configuration template
├── .env                   # Local configuration (DO NOT commit)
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

1. Start the bot: `python bot.py`
2. Send a message to the bot on Telegram to add a TODO
3. To test voice: send a voice message, confirm the transcription
4. To test Orchestra: `python orchestra.py --project /path/to/project`
5. For continuous loop: `python orchestra.py --project /path/to/project --loop 5m`

## .env configuration

- `TELEGRAM_BOT_TOKEN` — From @BotFather on Telegram
- `ALLOWED_CHAT_IDS` — Your Telegram chat ID (find it with @userinfobot), comma-separated
- `PROJECTS_BASE_DIR` — Base directory for your projects (e.g. /home/marco/projects)
- `OPENAI_API_KEY` — OpenAI API key for Whisper transcription
- `BOT_LANGUAGE` — Language for user-facing messages: `it` (Italian, default) or `en` (English)

## Code conventions

- All code and code comments in English
- User-facing messages (Telegram) are configurable via `BOT_LANGUAGE` env var
- Logging with the `logging` module (no print)
- Async wherever possible (the bot is async-based)
- Every bot handler function must have the `@authorized` decorator

## Component 1: Telegram Bot (bot.py)

### Commands

- `/start` — Show help
- `/projects` — Project list with inline keyboard
- `/project <name>` — Switch project (supports fuzzy match)
- `/status` — Current status
- `/recap` — Alias for /todos (backward compat)
- `/mode [auto|manual]` — Change Orchestra mode (auto: TODOs created and executed without approval; manual: proposed TODOs require user approval)

### Main flow

```
Telegram User
    │
    ├─ Text → _send_user_message() → writes to chat_history.md + .orchestra_wake
    │         → Orchestra uses the message as context for the next task
    │
    ├─ Voice → transcribe_voice() (OpenAI Whisper API)
    │         → shows transcription with Confirm/Cancel buttons
    │         → if confirmed: _send_user_message()
    │
    ├─ File → saves to project_dir
    │
    └─ Project selection → shows /todos (stats + paginated list)
```

### Chat with Orchestra

Bot-Orchestra communication happens through `chat_history.md` (append-only, per project):

1. User writes a message on Telegram
2. Bot saves it to `chat_history.md` and touches `.orchestra_wake` to wake Orchestra
3. Orchestra uses the message as context for the next task (via `format_for_prompt()`)
4. If the message asks to reprioritize a task (e.g. "do X first"), Orchestra updates TODO.md
5. TODOs are proposed directly in TODO.md during task execution

## Component 2: Orchestra (orchestra.py)

### Usage

```bash
# Single execution
python orchestra.py --project /path/to/project

# Continuous loop every 5 minutes
python orchestra.py --project /path/to/project --loop 5m

# With specific model
python orchestra.py --project /path/to/project --loop 30s --model opus
```

### Main flow

```
orchestra.py (loop)
    │
    ├─ Step A: periodic code review (every hour, if there are recent commits)
    │
    ├─ Step A3: on-demand UX review (triggered via .orchestra_run_ux_review)
    │
    ├─ Step A3b: check_reprioritization() → if user asked "do X first",
    │            raises the matching task's priority to high in TODO.md
    │
    ├─ Step A3c: check_deprioritization() → if user asked "postpone X" or "X can wait",
    │            lowers the matching task's priority to low in TODO.md
    │
    ├─ Step B: read_todos() → parse TODO.md, sort by priority (high > medium > low)
    │   └─ No tasks → wait for next cycle
    │
    ├─ Step B2 (manual mode): diagnose-first workflow
    │   ├─ diagnose_task() → read-only Claude call to analyze the problem (3 min max)
    │   ├─ Writes diagnosis to chat_history.md → user sees it immediately
    │   ├─ Sends approval request with diagnosis context via inline buttons
    │   └─ Waits for user approval before executing the fix
    │
    ├─ Step C: execute_task() → claude -p with prompt + chat_history context
    │   └─ Task completed → mark_task_done() in TODO.md (- [x] + date)
    │
    ├─ Step D: log result, notify Telegram
    │
    ├─ Step D2: deploy → if project has .claude/commands/deploy.md, execute via claude -p
    │   └─ No /deploy skill → skip (zero configuration)
    │
    └─ Step E: sleep(interval), repeat
```

### TODO.md format (for projects)

```markdown
## Section

- [ ] Task description | role | priority
- [x] Completed task | dev | high (2026-04-03)
```

- Fields separated by `|`: text, role (default: `dev`), priority (default: `medium`)
- Priority: `high`, `medium`, `low`
- When completed: `- [x]` with completion date appended
- The bot adds TODOs under the `## From Telegram` section

### Chat history (chat_history.md)

User-Orchestra conversation is managed by `chat_history.py` via a single `chat_history.md` file per project (append-only):

```markdown
- **user** [2026-04-03 14:30]: User's message

- **assistant** [2026-04-03 14:35]: Orchestra/Claude response
```

- Two roles: `user` (messages from Telegram) and `assistant` (responses from Orchestra)
- No pending state or complex tracking — pure conversation log
- Orchestra reads the last 20 entries as context for Claude prompts
- Proposed TODOs are written directly to TODO.md (auto mode) or saved to `.orchestra_pending_todos.json` for user approval (manual mode)

### Auto/manual mode

Per project, configurable via `/mode` or button in the Orchestra panel:
- **auto** (default): Orchestra creates TODOs and executes them without approval. `.orchestra_mode` file absent or contains "auto"
- **manual**: TODOs proposed by Claude are saved to `.orchestra_pending_todos.json` and user approves/rejects via Telegram

## Important technical notes

- `claude -p` is STATELESS: each Orchestra invocation is independent
- `--output-format json` returns `{result, cost_usd, session_id}`
- 10-minute timeout per task, 5 minutes for code/UX review and user messages
- Voice transcription uses the OpenAI Whisper API (`whisper-1`), not the local model
- Telegram voice files arrive as .ogg (opus), the Whisper API handles them natively
- Telegram has a 4096-char message limit, the bot splits at 4000 for safety
- The bot saves per-user state in memory (dict), lost on restart
- User messages are saved to chat_history.md and Orchestra uses them as task context
- TODOs are proposed directly in TODO.md during task execution

## Known issues

- On WSL2 systemd may not be available, use tmux as an alternative
- If Claude Code is not in systemd's PATH, specify the full path in ExecStart
- Orchestra is synchronous (blocking): one task at a time, sequential (supports parallel mode with --parallel N)
