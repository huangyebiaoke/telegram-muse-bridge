#!/usr/bin/env bash
# telegram-warm-wait.sh — keep a worker warm for Telegram follow-ups.
#
# After handling a batch, the worker runs this instead of ending its
# turn. It maintains the warm heartbeat the watch hook checks (while
# fresh, the hook will not wake a second worker) and prints one line:
#   NEW_MESSAGES   pending queue became non-empty; claim the next batch
#   IDLE_TIMEOUT   quiet for TELEGRAM_WARM_IDLE_SECS (default 180)
#   TOTAL_CAP      warm session hit TELEGRAM_WARM_CAP_SECS (default 1800)
#
# Env: TELEGRAM_HOOK_STATE_DIR (required), TELEGRAM_WARM_IDLE_SECS,
#      TELEGRAM_WARM_CAP_SECS.
set -euo pipefail

STATE_DIR="${TELEGRAM_HOOK_STATE_DIR:?TELEGRAM_HOOK_STATE_DIR not set}"
PENDING="$STATE_DIR/telegram-pending.json"
HEARTBEAT="$STATE_DIR/telegram-warm-heartbeat"
IDLE_SECS="${TELEGRAM_WARM_IDLE_SECS:-180}"
CAP_SECS="${TELEGRAM_WARM_CAP_SECS:-1800}"
mkdir -p "$STATE_DIR"

queue_size() {
  [ -f "$PENDING" ] || { echo 0; return; }
  python3 -c 'import json,sys
try: print(len(json.load(open(sys.argv[1])).get("messages",[])))
except Exception: print(0)' "$PENDING"
}

start=$(date +%s)
while true; do
  touch "$HEARTBEAT"
  if [ "$(queue_size)" -gt 0 ]; then
    echo "NEW_MESSAGES"
    exit 0
  fi
  elapsed=$(( $(date +%s) - start ))
  if [ "$elapsed" -ge "$CAP_SECS" ]; then
    echo "TOTAL_CAP"
    exit 0
  fi
  if [ "$elapsed" -ge "$IDLE_SECS" ]; then
    echo "IDLE_TIMEOUT"
    exit 0
  fi
  sleep 2
done
