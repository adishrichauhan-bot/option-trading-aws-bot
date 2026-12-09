#!/usr/bin/env bash
# Start live_trader.py in a detached tmux session unless it is already running.
# Safe to run from cron repeatedly: it never starts a second bot and never types
# into a tmux pane that is busy with another program.
#
#   bash start_trader.sh            # session "trader"
#   TRADER_TMUX_SESSION=x bash start_trader.sh
#
# Watch the bot: tmux attach -t trader   (detach: Ctrl+b, then d)
set -u
SESSION="${TRADER_TMUX_SESSION:-trader}"
BOT_DIR="$(cd "$(dirname "$0")" && pwd)"
stamp() { echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] $*"; }

# Two overlapping runs (e.g. @reboot and the morning job) must not both start a bot.
exec 9>"${TMPDIR:-/tmp}/start_trader_${SESSION}.lock"
if ! flock -n 9; then
    stamp "Another start is already in progress; nothing to do."
    exit 0
fi

if pgrep -f "python[0-9.]* live_trader\.py" >/dev/null; then
    stamp "Bot already running; nothing to do."
    exit 0
fi

if tmux has-session -t "$SESSION" 2>/dev/null; then
    pane_cmd="$(tmux display-message -p -t "$SESSION" '#{pane_current_command}')"
    if [ "$pane_cmd" != "bash" ] && [ "$pane_cmd" != "sh" ]; then
        stamp "tmux session '$SESSION' is busy with '$pane_cmd'; not starting the bot."
        exit 1
    fi
else
    # Explicit bash: cron sets SHELL=/bin/sh, which tmux would otherwise use.
    # 9>&-: the tmux server must not inherit (and hold) the start lock.
    tmux new-session -d -s "$SESSION" -c "$BOT_DIR" bash 9>&-
    sleep 1
fi

tmux send-keys -t "$SESSION" "cd $BOT_DIR && source .venv/bin/activate && python live_trader.py" Enter 9>&-
sleep 20
if pgrep -f "python[0-9.]* live_trader\.py" >/dev/null; then
    stamp "Bot started in tmux session '$SESSION'."
else
    stamp "Bot did not stay running. Last output:"
    tmux capture-pane -p -J -t "$SESSION" -S -15 | tail -15
    exit 1
fi
