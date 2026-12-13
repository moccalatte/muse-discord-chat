#!/usr/bin/env bash
# discord-gateway-watch.sh — check service + gateway connectivity every
# 60 seconds. Two conditions handled:
#   1. Service down -> run install-service.sh (restart + verify).
#   2. Service up but the gateway is wedged (disconnected without coming
#      back online for > 180s) -> restart as well, because systemd cannot
#      help a process that stays alive with a stuck websocket (observed
#      wedges of 43 and 16 minutes; 176 normal reconnects recovered
#      within 58s).
#      "gateway session resumed" counts as online: a resume ~1s after a
#      disconnect was once misread as a wedge, and the watcher restarted
#      a healthy service ~3 minutes after every resume.
# Wake the agent only when automatic repair fails or wedges repeat.
# Paths assume the gateway is cloned at ~/workspace/discord/gateway;
# adjust the constants below if yours lives elsewhere.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

DRY="0"
[ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ] && DRY="1"

LOG_FILE="${GATEWAY_LOG:-$HOME/workspace/discord/gateway/data/gateway.log}"
INSTALLER="$HOME/workspace/discord/gateway/install-service.sh"
TOKEN_STATE="$HOME/workspace/discord/gateway/data/token_rejected.state"
ENV_FILE="$HOME/workspace/discord/gateway/.env"
WATCH_LOG="$HOME/hooks/state/discord-gateway-watch.log"
RESTART_STATE="$HOME/hooks/state/discord-gateway-watch-last-conn-restart"
WEDGE_SECS=180
RESTART_COOLDOWN_SECS=600

# Epoch of the last log line matching the pattern; empty if none.
last_epoch() {
    local pattern="$1"
    local line ts
    line=$(grep -F "$pattern" "$LOG_FILE" 2>/dev/null | tail -n 1 || true)
    [ -n "$line" ] || return 1
    ts=$(echo "$line" | awk '{print $1" "$2}' | cut -d, -f1)
    date -d "$ts" +%s 2>/dev/null || return 1
}

# --- Condition 1: service down (original behavior, kept) ---
if ! systemctl is-active --quiet discord-gateway.service; then
    log "observation" "{\"service\":\"inactive\",\"dry_run\":$DRY}"
    if [ "$DRY" = "1" ]; then
        silent "dry-run: service down, installer not run"
        exit 0
    fi
    # Token/intent rejected (never restart after a token rejection):
    # the installer records the .env
    # mtime at rejection time. While .env is unchanged, restarting is
    # pointless — stay silent and wait for the owner to fix it.
    if [ -f "$TOKEN_STATE" ]; then
        recorded="$(cat "$TOKEN_STATE" 2>/dev/null || echo '')"
        current="$(stat -c %Y "$ENV_FILE" 2>/dev/null || echo '')"
        if [ -n "$recorded" ] && [ "$recorded" = "$current" ]; then
            silent "token rejected by Discord, .env unchanged — not restarting, waiting for the token to be fixed"
            exit 0
        fi
    fi
    rc=0
    "$INSTALLER" >>"$WATCH_LOG" 2>&1 || rc=$?
    if [ "$rc" = "2" ]; then
        log "observation" "{\"service\":\"token_rejected\"}"
        wake "Discord bot token rejected — reset the token in the portal / fix .env; the watchdog has stopped restarting" "{}"
        exit 0
    fi
    if [ "$rc" = "0" ] && systemctl is-active --quiet discord-gateway.service; then
        log "observation" "{\"service\":\"recovered\"}"
        silent "discord-gateway service recovered automatically by the installer"
        exit 0
    fi
    log "observation" "{\"service\":\"down_after_repair\"}"
    wake "discord-gateway service is down and self-heal failed" "{}"
    exit 0
fi

# --- Condition 2: service up, check gateway connectivity via gateway.log ---
NOW=$(date +%s)
DISC_EPOCH=$(last_epoch "gateway disconnect" || true)
ONLINE_EPOCH=$(last_epoch "online as" || true)
# A session resume is a successful reconnect; count it as online too.
RESUMED_EPOCH=$(last_epoch "gateway session resumed" || true)
if [ -n "$RESUMED_EPOCH" ] && { [ -z "$ONLINE_EPOCH" ] || [ "$RESUMED_EPOCH" -gt "$ONLINE_EPOCH" ]; }; then
    ONLINE_EPOCH="$RESUMED_EPOCH"
fi

if [ -z "$DISC_EPOCH" ] || [ -z "$ONLINE_EPOCH" ]; then
    log "observation" "{\"service\":\"active\",\"connectivity\":\"unknown_no_log_lines\"}"
    silent "service active, gateway log not yet sufficient for a connectivity check"
    exit 0
fi

if [ "$DISC_EPOCH" -le "$ONLINE_EPOCH" ]; then
    log "observation" "{\"service\":\"active\",\"connectivity\":\"online\"}"
    silent "discord-gateway service active and gateway online"
    exit 0
fi

WEDGED_FOR=$((NOW - DISC_EPOCH))
if [ "$WEDGED_FOR" -le "$WEDGE_SECS" ]; then
    log "observation" "{\"service\":\"active\",\"connectivity\":\"reconnecting\",\"wedged_for\":$WEDGED_FOR}"
    silent "service active, gateway disconnected ${WEDGED_FOR}s ago (within reconnect grace period)"
    exit 0
fi

# Wedged: last disconnect is newer than last online, already > 180s.
LAST_RESTART=0
[ -f "$RESTART_STATE" ] && LAST_RESTART=$(cat "$RESTART_STATE" 2>/dev/null || echo 0)
SINCE_RESTART=$((NOW - LAST_RESTART))
log "observation" "{\"service\":\"active\",\"connectivity\":\"wedged\",\"wedged_for\":$WEDGED_FOR,\"since_last_conn_restart\":$SINCE_RESTART,\"dry_run\":$DRY}"

if [ "$DRY" = "1" ]; then
    silent "dry-run: gateway wedged ${WEDGED_FOR}s, installer not run"
    exit 0
fi

if [ "$SINCE_RESTART" -le "$RESTART_COOLDOWN_SECS" ]; then
    # Already restarted for a wedge < 10 minutes ago and still wedged:
    # do not loop restarts; wake the agent to investigate (proxy/websocket).
    wake "discord gateway wedged and automatic restart has not recovered it" "{\"wedged_for\":$WEDGED_FOR,\"since_last_conn_restart\":$SINCE_RESTART}"
    exit 0
fi

rc=0
"$INSTALLER" >>"$WATCH_LOG" 2>&1 || rc=$?
if [ "$rc" = "2" ]; then
    log "observation" "{\"service\":\"token_rejected\"}"
    wake "Discord bot token rejected — reset the token in the portal / fix .env; the watchdog has stopped restarting" "{}"
    exit 0
fi
if [ "$rc" = "0" ]; then
    date +%s > "$RESTART_STATE"
    log "observation" "{\"service\":\"active\",\"connectivity\":\"restarted_for_wedge\",\"wedged_for\":$WEDGED_FOR}"
    silent "discord gateway wedged ${WEDGED_FOR}s, service restarted automatically by the installer"
    exit 0
fi

log "observation" "{\"service\":\"active\",\"connectivity\":\"wedge_restart_failed\"}"
wake "discord gateway wedged and automatic restart failed" "{\"wedged_for\":$WEDGED_FOR}"
