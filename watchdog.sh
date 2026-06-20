#!/bin/bash
# Watchdog for TeleClaudeBot — checks every 30s, restarts if dead.
# Do NOT run together with systemd Restart=always (pick one supervisor).
# Usage: nohup ./watchdog.sh &

BOT_DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$BOT_DIR/.bot.pid"
LOG=/tmp/watchdog_bot.log
VENV="$BOT_DIR/.venv/bin/activate"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $1" >> "$LOG"; }

while true; do
    if [ -f "$PID_FILE" ]; then
        PID=$(cat "$PID_FILE")
        if kill -0 "$PID" 2>/dev/null; then
            sleep 30
            continue
        fi
    fi

    log "Bot not running — restarting..."
    cd "$BOT_DIR"
    source "$VENV"
    python bot.py >> /tmp/bot_stdout.log 2>&1 &
    NEW_PID=$!
    sleep 3

    if kill -0 "$NEW_PID" 2>/dev/null; then
        log "Bot restarted (PID $NEW_PID)"
    else
        log "ERROR: Bot failed to start"
    fi

    sleep 30
done
