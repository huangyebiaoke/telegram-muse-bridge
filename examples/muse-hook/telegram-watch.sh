#!/usr/bin/env bash
# telegram-watch.sh — Muse hook polling script for telegram-muse-bridge.
#
# Protocol: source "$HATCH_HOOK_RUNTIME", end with exactly one
# silent "..." '{json}' or wake "..." '{json}'.
#
# Required env (set in the hook definition / deployment):
#   TELEGRAM_BRIDGE_DIR        dir containing telegram.py
#   TELEGRAM_BRIDGE_DATA_DIR   bridge data dir (token file lives here)
#   TELEGRAM_HOOK_STATE_DIR    hook state dir (pending queue lives here)
# Optional:
#   TELEGRAM_POLL_TIMEOUT      getUpdates long-poll seconds (default 0:
#                              the hook interval provides the cadence;
#                              keep this small so rounds stay short)
#
# Behavior:
#   - one poll round per run; messages land in telegram-pending.json
#   - wake new_telegram_messages when the queue is non-empty and no
#     fresh warm-worker heartbeat exists
#   - alert wakes (throttled to 1/hour each): auth_failed (401),
#     poll_failing (persistent failures >= 10 min), recovered
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

STATE_DIR="${TELEGRAM_HOOK_STATE_DIR:-$HATCH_HOOK_STATE_DIR}"
DATA_DIR="${TELEGRAM_BRIDGE_DATA_DIR:?TELEGRAM_BRIDGE_DATA_DIR not set}"
BRIDGE_DIR="${TELEGRAM_BRIDGE_DIR:?TELEGRAM_BRIDGE_DIR not set}"
PENDING="$STATE_DIR/telegram-pending.json"
WARM_HEARTBEAT="$STATE_DIR/telegram-warm-heartbeat"
ALERT_STATE="$STATE_DIR/telegram-alert-state.json"
POLL_TIMEOUT="${TELEGRAM_POLL_TIMEOUT:-0}"
mkdir -p "$STATE_DIR"

now_epoch() { date +%s; }
file_age() { # seconds since mtime, or 999999 if missing
  local f="$1"
  [ -f "$f" ] || { echo 999999; return; }
  echo $(( $(now_epoch) - $(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f") ))
}
queue_size() {
  [ -f "$PENDING" ] || { echo 0; return; }
  python3 -c 'import json,sys
try: print(len(json.load(open(sys.argv[1])).get("messages",[])))
except Exception: print(0)' "$PENDING"
}
alert_due() { # $1=alert kind; true if not alerted in the last hour
  python3 - "$ALERT_STATE" "$1" <<'PY'
import json, sys, time
path, kind = sys.argv[1], sys.argv[2]
try:
    state = json.load(open(path))
except Exception:
    state = {}
last = state.get(kind, 0)
if time.time() - last >= 3600:
    state[kind] = time.time()
    json.dump(state, open(path, "w"))
    sys.exit(0)
sys.exit(1)
PY
}
clear_alert() {
  python3 - "$ALERT_STATE" "$1" <<'PY'
import json, sys
path, kind = sys.argv[1], sys.argv[2]
try:
    state = json.load(open(path))
except Exception:
    state = {}
state.pop(kind, None)
json.dump(state, open(path, "w"))
PY
}

touch "$STATE_DIR/telegram-heartbeat"

# --- one poll round -------------------------------------------------------
poll_out=""
poll_rc=0
poll_out="$(TELEGRAM_BRIDGE_DATA_DIR="$DATA_DIR" \
  TELEGRAM_HOOK_STATE_DIR="$STATE_DIR" \
  python3 "$BRIDGE_DIR/telegram.py" poll --timeout "$POLL_TIMEOUT" 2>&1)" \
  || poll_rc=$?

if [ "$poll_rc" -ne 0 ]; then
  log "poll_failed" "{\"rc\":$poll_rc}"
  # Auth failure (401) or persistent failure: alert wake, throttled.
  status_file="$DATA_DIR/poll_status.json"
  auth_failed=0; failing_long=0
  if [ -f "$status_file" ]; then
    read -r auth_failed failing_long <<EOF
$(python3 - "$status_file" <<'PY'
import json, sys, time
from datetime import datetime
try:
    s = json.load(open(sys.argv[1]))
except Exception:
    s = {}
auth = 1 if s.get("auth_failed") else 0
long = 0
since = s.get("failing_since")
if since and s.get("consecutive_failures", 0) >= 3:
    try:
        t = datetime.strptime(since, "%Y-%m-%dT%H:%M:%S%z").timestamp()
        long = 1 if time.time() - t >= 600 else 0
    except Exception:
        pass
print(auth, long)
PY
)
EOF
  fi
  if [ "$auth_failed" = "1" ] && alert_due auth_failed; then
    wake "auth_failed" '{"detail":"Telegram bot token rejected (401); a new token from BotFather is needed"}'
    exit 0
  fi
  if [ "$failing_long" = "1" ] && alert_due poll_failing; then
    wake "poll_failing" '{"detail":"Telegram polling has been failing for 10+ minutes"}'
    exit 0
  fi
  silent "poll_failed" "{\"rc\":$poll_rc}"
  exit 0
fi

# Poll succeeded: if we previously alerted, announce recovery once.
recovered=""
for kind in auth_failed poll_failing; do
  if [ -f "$ALERT_STATE" ] && python3 -c 'import json,sys
sys.exit(0 if sys.argv[2] in json.load(open(sys.argv[1])) else 1)' \
      "$ALERT_STATE" "$kind" 2>/dev/null; then
    recovered="$kind"
    clear_alert "$kind"
  fi
done

size="$(queue_size)"
if [ "$size" -gt 0 ]; then
  if [ "$(file_age "$WARM_HEARTBEAT")" -lt 90 ]; then
    silent "warm_worker_on_duty" "{\"queue_size\":$size}"
  else
    wake "new_telegram_messages" "{\"queue_size\":$size}"
  fi
  exit 0
fi

if [ -n "$recovered" ]; then
  wake "recovered" "{\"kind\":\"$recovered\"}"
  exit 0
fi

silent "no_new_messages" '{}'
