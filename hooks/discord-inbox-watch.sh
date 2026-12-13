#!/usr/bin/env bash
# discord-inbox-watch.sh — wake a worker only when a new job lands in
# the inbox, plus a reaper: jobs stuck in processing/ for over 30
# minutes go back to the inbox.
# Paths assume the gateway is cloned at ~/workspace/discord/gateway;
# adjust the constants below if yours lives elsewhere.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

DATA="$HOME/workspace/discord/gateway/data"
DRY="0"
[ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ] && DRY="1"

inbox_count() {
    shopt -s nullglob
    local files=("$DATA/inbox/"*.json)
    echo "${#files[@]}"
}

reaped=0
# Reaper: processing/*.json older than 30 minutes.
while IFS= read -r -d '' f; do
    if [ "$DRY" = "1" ]; then
        log "observation" "{\"would_reap\":\"$f\"}"
    else
        mv "$f" "$DATA/inbox/"
        log "observation" "{\"reaped\":\"$f\"}"
    fi
    reaped=$((reaped + 1))
done < <(find "$DATA/processing" -maxdepth 1 -name '*.json' -mmin +30 -print0 2>/dev/null || true)

count="$(inbox_count)"
log "observation" "{\"inbox\":$count,\"reaped\":$reaped,\"dry_run\":$DRY}"

# Double-wake suppression: the first worker needs ~60 seconds to start
# and claim the job; without this, every poll would wake a new worker
# for the same job. A 1-minute cron remains the backstop if the first
# worker dies.
if [ "$count" -gt 0 ] || [ "$reaped" -gt 0 ]; then
    STATE_FILE="$HOME/hooks/state/discord-inbox-watch-last-wake"
    now="$(date +%s)"
    last="0"
    [ -f "$STATE_FILE" ] && last="$(cat "$STATE_FILE" 2>/dev/null || echo 0)"
    if [ "$DRY" = "1" ]; then
        wake "discord inbox has a job" "{\"inbox\":$count,\"reaped\":$reaped}"
    elif [ $((now - last)) -lt 120 ]; then
        silent "inbox has a job, but a worker was already woken $((now - last))s ago"
    else
        mkdir -p "$(dirname "$STATE_FILE")"
        echo "$now" > "$STATE_FILE"
        wake "discord inbox has a job" "{\"inbox\":$count,\"reaped\":$reaped}"
    fi
else
    silent "inbox empty"
fi
