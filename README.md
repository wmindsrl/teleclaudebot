# TeleClaudeBot

<img src="screenshots/avatar.png" width="180" align="right" alt="TeleClaudeBot">

Manage your coding projects from your phone. **TeleClaudeBot v2** is a thin Telegram bridge to persistent **Claude Code CLI** sessions — chat, TODOs, voice, deploy, and a Superpowers pipeline (spec → plan → build → review).

## Features

- **Persistent Claude sessions** — one `claude -p --resume` session per project, no separate executor process
- **Project management from mobile** — switch projects, view/add TODOs, track status and cost
- **Voice messages** — Whisper transcription with confirm/cancel
- **Draft streaming** — live response preview via Telegram `sendMessageDraft` (Bot API 10+)
- **Auto/manual mode** — Claude executes TODOs autonomously or waits for approval (`.orchestra_mode`)
- **Superpowers pipeline** — `/idea` → spec → plan → build (Composer or Claude fallback) → review
- **Deploy on demand** — `/deploy` runs `.claude/commands/deploy.md` when present
- **Cost tracking** — daily API cost warnings via `DAILY_COST_WARN_USD`
- **Secured** — whitelist by Telegram chat ID

## Architecture

```
Telegram (mobile)
    |
    v
 bot.py ── Telegram Bot + pipeline orchestration
    |         - project switching, TODO management
    |         - voice transcription (Whisper API)
    |         - draft streaming to Telegram
    |
    ├─ claude_bridge.py ── ClaudeInstance (chat, planner, reviewer, builder)
    ├─ cursor_bridge.py ── CursorInstance (Composer build, optional)
    ├─ pipeline.py / pipeline_runner.py ── Superpowers state machine
    ├─ deploy.py ── project deploy skill runner
    └─ cost_tracker.py ── daily cost warnings
```

Each project gets a persistent Claude session. Pipeline phases use dedicated roles (planner, builder, reviewer) with separate session IDs.

## Prerequisites

- Python 3.11+
- [Claude Code CLI](https://docs.anthropic.com/en/docs/claude-code) installed and authenticated
- Optional: [Cursor CLI](https://cursor.com/docs/cli/headless) (`agent`) for Composer builds
- Telegram bot token (from [@BotFather](https://t.me/BotFather))
- OpenAI API key (for Whisper voice transcription)

## Setup

```bash
git clone https://github.com/wmindsrl/teleclaudebot.git
cd teleclaudebot

python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env with your tokens and settings
```

### Environment variables

| Variable | Description | Required |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather | Yes |
| `ALLOWED_CHAT_IDS` | Comma-separated Telegram chat IDs | Yes |
| `PROJECTS_BASE_DIR` | Base directory for your projects | Yes |
| `OPENAI_API_KEY` | OpenAI API key for Whisper | Yes |
| `WHISPER_LANGUAGE` | Speech recognition language (default: `it`) | No |
| `CLAUDE_MODEL` | Claude model (default: `opus`) | No |
| `DAILY_COST_WARN_USD` | Daily cost threshold for warnings (default: `5.0`) | No |
| `DRAFT_STREAMING_ENABLED` | Live draft streaming (default: `true`) | No |
| `DRAFT_UPDATE_INTERVAL_MS` | Draft update interval (default: `300`) | No |
| `CURSOR_MODEL` | Composer model for builds (default: `composer-2.5`) | No |
| `PIPELINE_AUTO_ADVANCE` | Auto-advance after spec/plan approval (default: `false`) | No |
| `BUILD_MAX_CHAIN` | Max tasks per `/build all` (default: `50`) | No |
| `LOG_DIR` | Log directory (default: `./logs`) | No |
| `MAX_UPLOAD_MB` | Max Telegram file upload size in MB (default: `10`) | No |

## Production notes

Before going live on a real host:

1. Run on a **dedicated VM/user** — authorized Telegram chats can execute code in `PROJECTS_BASE_DIR` via Claude (`bypassPermissions`).
2. Customize `claude-telegram-bot.service` (user, paths, `PATH` for `claude` / `agent`).
3. Use **systemd OR `watchdog.sh`**, not both.
4. Startup checks verify `claude` CLI and writable `PROJECTS_BASE_DIR` before polling.
5. Voice messages require **Confirm/Cancel** before being sent to Claude.
6. Project names and file uploads are validated (path traversal blocked, upload size/type limits).

## Usage

### Start the bot

```bash
python bot.py
```

### Telegram commands

| Command | Description |
|---|---|
| `/start` | Show help |
| `/projects` | List projects with inline keyboard |
| `/status` | Project status panel |
| `/todos` | Paginated TODO list |
| `/mode [auto\|manual]` | Toggle execution mode |
| `/restart` | Restart Claude session |
| `/deploy` | Run project deploy skill |
| `/idea <text>` | Start Superpowers pipeline |
| `/pipeline` | Pipeline status (`/pipeline reset` to clear) |
| `/plan` | Generate or approve plan |
| `/build [all]` | Execute next task or all pending tasks |
| `/review` | Run code review phase |

### Deploy skill

Create `.claude/commands/deploy.md` in your project (Claude Code slash command). Then use `/deploy` or the **Deploy** button in the status panel.

### Superpowers pipeline

New projects get `docs/superpowers/{specs,plans,reviews}/` scaffolded automatically.

1. `/idea Add OAuth login` — brainstorming + spec
2. Approve spec → implementation plan
3. `/build` or `/build all` — execute plan tasks (Composer if available, else Claude builder)
4. `/review` — read-only code review report

## Running as a service

### systemd

```bash
sudo cp claude-telegram-bot.service /etc/systemd/system/
sudo systemctl enable claude-telegram-bot
sudo systemctl start claude-telegram-bot
```

### tmux (WSL2 alternative)

```bash
tmux new-session -d -s telebot 'cd /path/to/teleclaudebot && source .venv/bin/activate && python bot.py'
```

## Project structure

```
teleclaudebot/
├── bot.py                 # Telegram Bot — main entry point
├── claude_bridge.py       # Claude Code CLI bridge (persistent sessions)
├── cursor_bridge.py       # Cursor Composer CLI bridge (optional builder)
├── pipeline.py            # Superpowers pipeline state machine
├── pipeline_runner.py     # Phase transitions and prompts
├── agent_prompts.py       # System prompts per role
├── agent_registry.py      # Instance registry per project/role
├── deploy.py              # Deploy skill detection and prompt
├── cost_tracker.py        # Daily API cost tracking
├── project_scaffold.py    # New project directory scaffold
├── config.py              # Environment configuration
├── test_pipeline.py       # Pipeline unit tests
├── test_deploy_cost.py    # Deploy/cost unit tests
├── requirements.txt
└── .env.example
```

## Testing

```bash
python -m pytest test_pipeline.py test_deploy_cost.py -q
```

## License

MIT
