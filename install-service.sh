#!/usr/bin/env bash
# install-service.sh — idempotent installer + self-heal for the Discord
# gateway. Used for the initial deploy AND by the watchdog. Never hide
# pip's stderr: errors must be on record.
#
# Honest verification:
# verify() used to check only that the service was active and discord
# imported, so during a proxy outage the installer reported "OK"
# repeatedly while the bot never came online. Now the installer waits
# for a new "online as" line in gateway.log. Active-but-not-online
# (wedged proxy) is NOT an installer failure: the service is left
# running (the systemd loop is what recovers it) and the watchdog
# watches for wedges. Token/intent rejected = stop restarting, exit 2,
# and let the watchdog wake the agent.
set -euo pipefail

GATEWAY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$GATEWAY_DIR/venv"
PY="$VENV/bin/python"
UNIT_SRC="$GATEWAY_DIR/discord-gateway.service"
UNIT_DST="/etc/systemd/system/discord-gateway.service"
WHEELHOUSE="$GATEWAY_DIR/wheelhouse"
LOG_FILE="$GATEWAY_DIR/data/gateway.log"
TOKEN_STATE="$GATEWAY_DIR/data/token_rejected.state"

log() { echo "[install-service] $*"; }

ensure_venv() {
    # The guard uses the service's EXACT interpreter (venv/bin/python),
    # not `python3` from PATH — that guard once passed while the service
    # crash-looped on ModuleNotFoundError.
    if [ -x "$PY" ] && "$PY" -c "import discord; assert discord.__version__ == '2.7.1'" 2>/dev/null; then
        log "venv OK (discord.py $($PY -c 'import discord; print(discord.__version__)'))"
        return 0
    fi
    log "venv broken / discord.py cannot be imported from $PY — rebuilding"
    rm -rf "$VENV"
    python3 -m venv "$VENV"
    # Try offline from the wheelhouse first; fall back to PyPI.
    if ! "$VENV/bin/pip" install --no-index --find-links "$WHEELHOUSE" "discord.py==2.7.1"; then
        log "wheelhouse failed, falling back to PyPI"
        "$VENV/bin/pip" install -r "$GATEWAY_DIR/requirements.txt"
    fi
    "$PY" -c "import discord; assert discord.__version__ == '2.7.1'"
    log "venv rebuilt OK"
}

install_unit() {
    local changed=0
    if [ ! -f "$UNIT_DST" ] || ! cmp -s "$UNIT_SRC" "$UNIT_DST"; then
        install -m 644 "$UNIT_SRC" "$UNIT_DST"
        systemctl daemon-reload
        changed=1
        log "systemd unit installed/updated"
    fi
    systemctl enable discord-gateway.service >/dev/null 2>&1 || true
    echo "$changed"
}

# New log lines since line count $1. Deliberately offset-based, not
# timestamp-based: the interactive shell and the service log may use
# different timezones, and comparing timestamp strings once produced a
# false negative (bot online, installer reporting not online).
new_log_lines() {
    local before="$1" total
    [ -f "$LOG_FILE" ] || return 0
    total=$(wc -l < "$LOG_FILE")
    if [ "$total" -lt "$before" ]; then
        before=0  # log truncated/rotated: treat every line as new
    fi
    tail -n +"$((before + 1))" "$LOG_FILE"
}

online_since() {
    new_log_lines "$1" | grep -q "online as"
}

# Token/intent rejected since the restart? bot.py logs it explicitly;
# the journal is the fallback if the process died before logging.
auth_rejected_since() {
    local lines_before="$1" restart_epoch="$2"
    if new_log_lines "$lines_before" \
            | grep -q "token rejected by Discord\|intent rejected by Discord"; then
        return 0
    fi
    journalctl -u discord-gateway.service --since "@$restart_epoch" --no-pager 2>/dev/null \
        | grep -qi "LoginFailure\|PrivilegedIntentsRequired"
}

main() {
    if [ ! -f "$GATEWAY_DIR/.env" ]; then
        log "ERROR: no .env in $GATEWAY_DIR (token not installed yet)"
        exit 1
    fi
    ensure_venv
    local unit_changed
    unit_changed="$(install_unit)"

    local attempt=0
    while [ "$attempt" -lt 2 ]; do
        attempt=$((attempt + 1))
        local restart_epoch lines_before
        restart_epoch="$(date +%s)"
        lines_before=0
        [ -f "$LOG_FILE" ] && lines_before=$(wc -l < "$LOG_FILE")
        # Always restart: bot.py/bridge.py can change without the unit changing.
        systemctl restart discord-gateway.service
        log "service restarted (attempt $attempt), waiting up to 45 seconds for online..."
        local deadline=$(( $(date +%s) + 45 ))
        while [ "$(date +%s)" -lt "$deadline" ]; do
            if online_since "$lines_before"; then
                rm -f "$TOKEN_STATE"
                log "OK: gateway ONLINE (new 'online as' line in the log)"
                systemctl status discord-gateway.service --no-pager | head -n 12
                exit 0
            fi
            sleep 3
        done

        if auth_rejected_since "$lines_before" "$restart_epoch"; then
            # Restarting will not help a rejected token/intent. Stop the
            # service, record the .env mtime, exit 2: the watchdog wakes
            # the agent and does not restart again until .env changes.
            log "ERROR: token/intent rejected by Discord — stopping service, no more restarts"
            systemctl stop discord-gateway.service || true
            stat -c %Y "$GATEWAY_DIR/.env" > "$TOKEN_STATE" 2>/dev/null || true
            exit 2
        fi

        if systemctl is-active --quiet discord-gateway.service \
                && "$PY" -c "import discord" 2>/dev/null; then
            # Active but not online yet: usually a wedged egress proxy.
            # Not an installer failure; the systemd loop + watchdog watch
            # it. Report honestly, never claim online OK.
            log "WARNING: service active but gateway NOT online after 45 seconds (proxy?) — leaving it running, watchdog is watching"
            exit 0
        fi

        log "verification failed (attempt $attempt/2): service not active"
        systemctl status discord-gateway.service --no-pager | tail -n 30 || true
        journalctl -u discord-gateway.service --no-pager -n 40 || true
    done

    # Failed twice: stop the service + exit 1 so the watchdog wakes
    # the agent. Never stay silent.
    log "ERROR: failed twice — stopping service, exit 1 (watchdog will wake the agent)"
    systemctl stop discord-gateway.service || true
    exit 1
}

main "$@"
