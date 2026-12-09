#!/usr/bin/env bash
# End-to-end daily start, meant for cron:
#   1. Fresh Fyers TOTP login (falls back to cached token / refresh token).
#   2. Start live_trader.py in a detached tmux session if it is not running.
#
# Cron (server clock UTC, 07:15 IST Mon-Fri, and after a reboot):
#   45 1 * * 1-5 bash ~/option-trading-aws-bot/daily_start.sh >> ~/trader_daily.log 2>&1
#   @reboot sleep 120 && bash ~/option-trading-aws-bot/daily_start.sh >> ~/trader_daily.log 2>&1
set -u
BOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$BOT_DIR" || exit 1
stamp() { echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] $*"; }

stamp "=== daily start ==="
if .venv/bin/python auth.py --totp; then
    login=ok
elif .venv/bin/python auth.py --auto; then
    login=ok
else
    login=failed
    stamp "Fyers login FAILED. Starting the bot anyway; it retries login itself and will report NOT READY if it cannot."
fi

bash "$BOT_DIR/start_trader.sh"
start_status=$?
stamp "=== done: login=$login, bot_start_exit=$start_status ==="
[ "$login" = ok ] && [ "$start_status" -eq 0 ]
