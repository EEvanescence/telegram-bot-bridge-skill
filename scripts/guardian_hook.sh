#!/usr/bin/env bash
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

result="$(python3 - <<'PY'
import json, time
from pathlib import Path

root = Path.home() / "workspace" / "telegram-bot"
try:
    config = json.loads((root / "config.json").read_text(encoding="utf-8"))
except Exception:
    config = {}
if not config.get("owner_id"):
    print("silent setup-incomplete")
    raise SystemExit

try:
    state = json.loads((root / "transport" / "state.json").read_text(encoding="utf-8"))
except Exception:
    state = {}
replied = set(state.get("replied_update_ids") or [])
pending = []
try:
    for line in (root / "transport" / "inbox.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if item.get("update_id") not in replied:
            pending.append(item)
except FileNotFoundError:
    pass

now = int(time.time())
heartbeat_at = int(state.get("heartbeat_at") or 0)
heartbeat_age = now - heartbeat_at if heartbeat_at else 999999
stale_pending = pending

if stale_pending:
    oldest = min(stale_pending, key=lambda p: int(p.get("received_at") or now))
    print(f"wake pending-trigger-{oldest.get('update_id')}")
elif heartbeat_age > 120:
    print(f"wake stale-heartbeat-{heartbeat_at}")
else:
    print("silent healthy")
PY
)"

decision="${result%% *}"
reason="${result#* }"
state_file="$HATCH_HOOK_STATE_DIR/last_wake"
mkdir -p "$HATCH_HOOK_STATE_DIR"

# A stale heartbeat with nothing pending is a dead listener, and the
# hook can fix that itself: restart it detached, inheriting this
# script's egress proxy environment, and stay silent. No agent wake,
# no tokens. Only if a restart was already tried recently and the
# heartbeat is still stale does the agent get woken.
case "$reason" in
  stale-heartbeat-*)
    if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
      silent "telegram bridge dry-run would restart listener ($reason)" '{}'
    fi
    restart_file="$HATCH_HOOK_STATE_DIR/last_restart"
    last_restart=0
    if [ -f "$restart_file" ]; then
      read -r last_restart < "$restart_file" || true
    fi
    now="$(date +%s)"
    if [ $((now - last_restart)) -ge 180 ]; then
      printf '%s\n' "$now" > "$restart_file"
      bash "$HOME/workspace/telegram-bot/transport/bin/start_listener.sh" >/dev/null 2>&1 || true
      log "telegram guardian restarted listener" "{\"reason\": \"$reason\"}"
      silent "telegram bridge restarted listener ($reason)" '{}'
    fi
    ;;
esac

if [ "$decision" = "wake" ]; then
  last_reason=""
  last_at=0
  if [ -f "$state_file" ]; then
    read -r last_reason last_at < "$state_file" || true
  fi
  now="$(date +%s)"
  if [ "$reason" = "$last_reason" ] && [ $((now - last_at)) -lt 600 ]; then
    silent "guardian cooldown for $reason" '{}'
  fi
  if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
    printf '%s %s\n' "$reason" "$now" > "$state_file"
  fi
  log "telegram guardian wake" "{\"reason\": \"$reason\"}"
  wake "Telegram bridge guardian: $reason" "{\"reason\": \"$reason\"}"
else
  silent "telegram bridge $reason" '{}'
fi
