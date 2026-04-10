# TeleClaudeBot

Manage your coding projects from your phone. A two-component system that combines a **Telegram Bot** for mobile interaction with **Orchestra**, an autonomous task executor powered by Claude Code CLI.

Send a text or voice message from Telegram, and Orchestra picks it up, executes tasks, runs code reviews, and deploys — all while keeping you in the loop via chat.

## Features

- **Project management from mobile** — switch between projects, view/add TODOs, track progress
- **Voice messages** — speak your tasks, Whisper transcribes, you confirm with one tap
- **Two-way chat with Claude** — ask questions, give instructions, reprioritize tasks mid-flight
- **Autonomous task execution** — Orchestra reads TODO.md, executes tasks via `claude -p`, marks them done
- **Auto/manual mode** — auto mode runs tasks without approval; manual mode sends inline approve/reject buttons
- **Periodic code reviews** — automatic code review every hour when there are new commits
- **On-demand UX reviews** — trigger a UX analysis of your project
- **Smart deploy** — if your project has a `.claude/commands/deploy.md` skill, Orchestra runs it after completing tasks
- **Priority management** — say "do X first" or "postpone Y" and Orchestra reprioritizes TODO.md
- **Parallel execution** — run multiple tasks concurrently with `--parallel N`
- **Cost tracking** — daily cost warnings when Orchestra exceeds your threshold
- **Multi-language** — Italian and English UI, configurable per instance
- **Secured** — whitelist by Telegram chat ID

## Screenshots

> Screenshots coming soon — see [`screenshots/TAKE_SCREENSHOTS.md`](screenshots/TAKE_SCREENSHOTS.md) for the list of screenshots to capture.

<!-- Uncomment these as you add the actual screenshot files:
![Project selection](screenshots/projects.png)
![Voice transcription](screenshots/voice.png)
![TODO list](screenshots/todos.png)
![Orchestra status](screenshots/orchestra.png)
![Ask Claude](screenshots/ask.png)
-->

## Architecture

```
Telegram (mobile)
    |
    v
 bot.py ── Telegram Bot
    |         - project switching, TODO management
    |         - voice transcription (Whisper API)
    |         - chat bridge to Orchestra
    |
    |  chat_history.md (append-only, per project)
    |  .orchestra_wake (file touch = wake signal)
    |
    v
 orchestra.py ── Task Executor
              - reads TODO.md, sorts by priority
              - executes tasks via claude -p
              - code reviews, UX reviews
              - deploy via project skills
              - notifies results back to Telegram
```

## Prerequisites

- Python 3.11+
- [Claude Code CLI](https://docs.anthropic.com/en/docs/claude-code) installed and authenticated
- A Telegram bot token (from [@BotFather](https://t.me/BotFather))
- OpenAI API key (for Whisper voice transcription)

## Setup

```bash
# Clone the repo
git clone https://github.com/wmindsrl/teleclaudebot.git
cd teleclaudebot

# Create virtual environment
python -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Configure environment
cp .env.example .env
# Edit .env with your tokens and settings
```

### Environment variables

| Variable | Description | Required |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather | Yes |
| `ALLOWED_CHAT_IDS` | Comma-separated Telegram chat IDs (find yours with [@userinfobot](https://t.me/userinfobot)) | Yes |
| `PROJECTS_BASE_DIR` | Base directory for your projects | Yes |
| `OPENAI_API_KEY` | OpenAI API key for Whisper transcription | Yes |
| `BOT_LANGUAGE` | `it` (default) or `en` | No |
| `WHISPER_LANGUAGE` | Language code for speech recognition (default: `it`) | No |
| `ORCHESTRA_DAILY_COST_WARN_USD` | Daily cost threshold for warnings (default: `5.0`) | No |
| `ORCHESTRA_RESPONDER_MODEL` | Model for quick replies, e.g. `haiku` (default: same as task model) | No |
| `RECAP_INTERVAL_SECONDS` | Interval for periodic recap messages (default: `3600`) | No |

## Usage

### Start the bot

```bash
python bot.py
```

The bot auto-launches Orchestra for each active project. You can also run Orchestra standalone:

```bash
# Single execution on a project
python orchestra.py --project /path/to/project

# Continuous loop (every 5 minutes)
python orchestra.py --project /path/to/project --loop 5m

# With specific model and parallel tasks
python orchestra.py --project /path/to/project --loop 30s --model opus --parallel 3
```

### Telegram commands

| Command | Description |
|---|---|
| `/start` | Show help |
| `/projects` | List projects with inline keyboard |
| `/recap` | Dashboard — stats, top tasks, recent completed |
| `/todos` | Paginated detailed TODO list with inline actions |
| `/ask <message>` | Send a message to Orchestra (alias: `/chiedi`) |
| `/orchestra` | Orchestra control panel — start/stop, status |
| `/mode [auto\|manual]` | Toggle Orchestra approval mode |
| `/ux` | Trigger a UX review for the current project |
| `/review` | Add a code review task to TODO.md |
| `/stato` | Show all active Orchestra processes |
| `/restart` | Restart the bot |

### Interacting with Orchestra

- **Send a text message** — it gets saved to the project's `chat_history.md` and Orchestra uses it as context
- **Send a voice message** — transcribed via Whisper, shown for confirmation, then treated as text
- **Send a file** — saved directly to the project directory
- **Reprioritize** — say "do X first" or "postpone Y" and Orchestra updates TODO.md priorities
- **Ask questions** — Orchestra responds via chat, independent of the task execution loop

### TODO.md format

Projects use a simple TODO.md format that Orchestra reads and updates:

```markdown
## Feature Section

- [ ] Implement login page | dev | high
- [ ] Write API tests | dev | medium
- [x] Fix navbar bug | dev | high (2026-04-03)
```

Fields: `description | role | priority` (role and priority are optional, defaults: `dev`, `medium`).

## Running as a service

### systemd

```bash
# Edit the service file paths, then:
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
├── bot.py                 # Telegram Bot — mobile interface
├── orchestra.py           # Orchestra — task execution loop
├── chat_history.py        # Shared module — append-only chat log
├── i18n.py                # Internationalization (loads from locales/)
├── locales/               # Translation files (en.json, it.json)
├── requirements.txt       # Python dependencies
├── .env.example           # Configuration template
└── claude-telegram-bot.service  # systemd unit file
```

## License

MIT
