#!/usr/bin/env python3
"""doctor.py — self-check for the Muse Discord gateway.

Prints one line per check: OK, NOTE, or PROBLEM, with the fix for every
problem. Never prints secret values. Exit code 1 if any PROBLEM.

Usage:
  venv/bin/python doctor.py                  # run all checks
  venv/bin/python doctor.py --wait-mention 600
      # wait up to N seconds for a new inbox job (mention the bot to
      # prove the intake path end to end)
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"

problems = 0


def ok(msg: str) -> None:
    print(f"OK      {msg}")


def note(msg: str) -> None:
    print(f"NOTE    {msg}")


def problem(msg: str, fix: str) -> None:
    global problems
    problems += 1
    print(f"PROBLEM {msg}")
    print(f"        fix: {fix}")


def load_env() -> dict:
    env = {}
    path = BASE / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip()
    return env


def check_env() -> dict:
    path = BASE / ".env"
    if not path.exists():
        problem(".env is missing",
                "cp .env.example .env, fill it in, chmod 600 .env (see SETUP.md)")
        return {}
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        problem(f".env permissions are {oct(mode)} (group/other can read it)",
                "chmod 600 .env")
    else:
        ok(".env exists with owner-only permissions")
    env = load_env()
    if env.get("DISCORD_BOT_TOKEN"):
        ok("DISCORD_BOT_TOKEN is set (value not shown)")
    else:
        problem("DISCORD_BOT_TOKEN is empty",
                "reset the token in the Developer Portal and put it in .env")
    ids = [x for x in env.get("ALLOWED_USER_IDS", "").split(",") if x.strip().isdigit()]
    if ids:
        ok(f"ALLOWED_USER_IDS has {len(ids)} user(s)")
    else:
        problem("ALLOWED_USER_IDS is empty — the bot refuses to start",
                "put your Discord user ID in .env (Developer Mode -> Copy ID)")
    if env.get("GUILD_ID", "").isdigit():
        ok("GUILD_ID is set")
    else:
        note("GUILD_ID is not set (optional, but recommended)")
    if env.get("UPDATE_CHECK", "1") == "0":
        note("update checks are disabled (UPDATE_CHECK=0)")
    return env


def check_version() -> None:
    path = BASE / "VERSION"
    if path.exists():
        ok(f"version {path.read_text(encoding='utf-8').strip()}")
    else:
        note("no VERSION file — update notices are disabled")


def check_venv() -> None:
    python = BASE / "venv" / "bin" / "python"
    if not python.exists():
        problem("venv/ is missing", "run ./install-service.sh")
        return
    result = subprocess.run(
        [str(python), "-c", "import discord; print(discord.__version__)"],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode == 0:
        ok(f"venv python imports discord.py {result.stdout.strip()}")
    else:
        problem("venv python cannot import discord.py",
                "run ./install-service.sh to rebuild the venv")


def check_queues() -> None:
    now = time.time()
    for name in ("inbox", "processing", "outbox", "outbox_done",
                 "outbox_failed", "attachments", "control", "control_done"):
        path = DATA / name
        if not path.is_dir():
            problem(f"data/{name}/ is missing",
                    "start the bot once (it creates the queues) or mkdir it")
            return
        if not os.access(path, os.W_OK):
            problem(f"data/{name}/ is not writable", "fix ownership/permissions")
            return
    ok("queue directories exist and are writable")

    def oldest_age(directory: Path) -> float | None:
        files = [f for f in directory.glob("*.json") if f.is_file()]
        if not files:
            return None
        return now - min(f.stat().st_mtime for f in files)

    age = oldest_age(DATA / "inbox")
    if age is not None and age > 1800:
        problem(f"oldest inbox job is {age / 60:.0f} minutes old — no worker is picking up",
                "check the inbox hook and the 5-minute cron are registered")
    age = oldest_age(DATA / "processing")
    if age is not None and age > 1800:
        problem(f"a job has been in processing/ for {age / 60:.0f} minutes",
                "the inbox hook reaper returns it after 30 minutes; "
                "check why the worker died")
    age = oldest_age(DATA / "outbox")
    if age is not None and age > 600:
        problem(f"an outbox reply has waited {age / 60:.0f} minutes — the bot is not sending",
                "check the service and data/gateway.log")
    age = oldest_age(DATA / "control")
    if age is not None and age > 600:
        problem(f"a control file has waited {age / 60:.0f} minutes — the bot is not applying it",
                "check the service and data/gateway.log")

    for name in ("sessions.json", "processed_ids.json", "sent_ledger.json",
                 "approval_notice.json", "renamed_threads.json",
                 "sidechat_map.json", "update_notice.json"):
        path = DATA / name
        if path.exists():
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                problem(f"data/{name} is not valid JSON",
                        "inspect it by hand; the bot rewrites state atomically, "
                        "so corruption means something else wrote there")


def check_standby() -> None:
    """Standby heartbeats are optional (fast path); stale is a NOTE,
    never a PROBLEM — hook/cron still cover the thread."""
    standby = DATA / "standby"
    if not standby.is_dir():
        note("no standby agents yet (fast path arms per active thread)")
        return
    now = time.time()
    fresh = {"waiting": 30, "job_found": 60, "processing": 300}
    alive = stale = corrupt = 0
    for path in sorted(standby.glob("*.json")):
        try:
            hb = json.loads(path.read_text(encoding="utf-8"))
            age = now - float(hb["last_seen"])
            state = hb.get("state")
        except (ValueError, OSError, KeyError, TypeError):
            corrupt += 1
            continue
        if state in fresh and -5 <= age <= fresh[state]:
            alive += 1
        elif age > 7 * 86400:
            stale += 1
    if alive:
        ok(f"{alive} standby agent(s) alive (fast path)")
    else:
        note("no standby agent alive right now (hook/cron cover replies)")
    if corrupt:
        note(f"{corrupt} corrupt standby heartbeat(s) — treated as not covered")
    if stale:
        note(f"{stale} standby heartbeat(s) older than 7 days — safe to delete")


def check_log_and_service() -> None:
    if (DATA / "token_rejected.state").exists():
        problem("the token was rejected and restarts are paused",
                "fix .env / reset the token in the portal, then run "
                "./install-service.sh")
    log_path = DATA / "gateway.log"
    if not log_path.exists():
        problem("data/gateway.log does not exist — the bot never ran",
                "run ./install-service.sh")
        return
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    last_online = max((i for i, l in enumerate(lines) if "online as" in l),
                      default=-1)
    last_disconnect = max(
        (i for i, l in enumerate(lines) if "gateway disconnect" in l), default=-1)
    last_resume = max(
        (i for i, l in enumerate(lines) if "gateway session resumed" in l),
        default=-1)
    if last_online < 0:
        problem("the bot has never logged 'online as'",
                "check the token, MESSAGE CONTENT INTENT, and network egress")
    elif max(last_disconnect, -1) > max(last_online, last_resume):
        problem("the gateway disconnected and has not come back online",
                "the watchdog should restart it within ~4 minutes; "
                "if it persists, check network egress")
    else:
        ok("gateway log shows the bot online")

    try:
        result = subprocess.run(
            ["systemctl", "is-active", "discord-gateway"],
            capture_output=True, text=True, timeout=10,
        )
        state = result.stdout.strip()
        if state == "active":
            ok("systemd service discord-gateway is active")
        elif state:
            problem(f"systemd service discord-gateway is {state}",
                    "run ./install-service.sh")
    except (OSError, subprocess.TimeoutExpired):
        note("systemctl not available — service state not checked")


def check_hooks() -> None:
    hooks = Path.home() / "hooks" / "scripts"
    for name in ("discord-inbox-watch.sh", "discord-gateway-watch.sh"):
        if (hooks / name).exists():
            ok(f"hook script {name} present")
        else:
            note(f"hook script {name} not in ~/hooks/scripts "
                 "(fine if registered from elsewhere; see SETUP.md step 5)")


def wait_mention(seconds: int) -> int:
    inbox = DATA / "inbox"
    seen = {f.name for f in inbox.glob("*.json")}
    print(f"waiting up to {seconds}s for a new inbox job — mention the bot...")
    deadline = time.time() + seconds
    while time.time() < deadline:
        current = {f.name for f in inbox.glob("*.json")}
        new = current - seen
        if new:
            print(f"OK      new job arrived: {sorted(new)[0]}")
            return 0
        time.sleep(2)
    print("PROBLEM no job arrived — check the bot is online, you are in "
          "ALLOWED_USER_IDS, and MESSAGE CONTENT INTENT is on")
    return 1


def main() -> int:
    if "--wait-mention" in sys.argv:
        index = sys.argv.index("--wait-mention")
        seconds = int(sys.argv[index + 1]) if index + 1 < len(sys.argv) else 600
        return wait_mention(seconds)
    check_env()
    check_version()
    check_venv()
    check_queues()
    check_standby()
    check_log_and_service()
    check_hooks()
    print()
    if problems:
        print(f"{problems} problem(s) found — fixes are listed above.")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
