#!/usr/bin/env bash
# Start the Telegram listener detached from any chat, so the app does
# not show the chat as busy while it long-polls. The listener lock
# refuses a second copy, so running this while one is alive is safe.
# A systemd unit does not work here: the service environment has no
# egress proxy variables, so Bot API calls fail. The guardian hook
# restarts the listener itself instead, inheriting the hook proxy env.
set -euo pipefail
mkdir -p "$HOME/workspace/telegram-bot/transport"
setsid nohup python3 "$HOME/workspace/telegram-bot/transport/bin/telegram_listener.py" --continuous \
  >> "$HOME/workspace/telegram-bot/transport/listener.log" 2>&1 < /dev/null &
echo "listener start requested pid $!"
