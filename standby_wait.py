#!/usr/bin/env python3
"""standby_wait.py — deterministic wait for a standby agent (fast path).

A standby agent living in a Discord thread's mirror side chat runs
``wait`` and blocks here (a plain script poll, zero model tokens while
idle) until a job for its thread lands in the inbox. The script only
reports the job id/path; claiming and answering stay with the agent,
exactly like the cold-start worker path.

Subcommands:
  wait   --data DIR --thread ID [--timeout 2700] [--poll 2]
         Exit 0: job found (JSON on stdout). Exit 3: idle timeout.
         Exit 4: another waiter already owns this thread.
  touch  --data DIR --thread ID --state processing
         Update the heartbeat state (agent marks itself busy).
  check  --data DIR
         Print how many inbox jobs are NOT covered by a fresh standby
         heartbeat. The inbox hook uses this to avoid waking a cold
         worker for a job a standby is about to claim. Fail-open: any
         doubt counts as uncovered, so the cold path still runs.
  status --data DIR
         Print standby heartbeats as JSON (doctor / humans).

Heartbeat: data/standby/<thread>.json, written atomically. Freshness
windows (seconds): waiting 30 (script refreshes while polling),
job_found 60 (agent waking up and claiming), processing 300 (agent
busy; after that a queued job may go to a cold worker in parallel).
Any other state, a stale heartbeat, or a corrupt file = not covered.
"""
import argparse
import fcntl
import math
import json
import os
import signal
import sys
import tempfile
import time
from pathlib import Path

FRESH_WINDOWS = {"waiting": 30, "job_found": 60, "processing": 300}
HEARTBEAT_REFRESH = 10


def session_key(job):
    """Thread id, or channel id for DMs / channel fallback. '' if none.
    Discord ids are digits; anything else is rejected so a crafted job
    or argument can never become a path outside data/standby/."""
    if not isinstance(job, dict):
        return ""
    key = job.get("thread_id") or job.get("channel_id")
    key = str(key) if key else ""
    return key if key.isdigit() else ""


def valid_thread(thread):
    return str(thread).isdigit()


def atomic_write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def heartbeat_path(data, thread):
    return data / "standby" / f"{thread}.json"


def write_heartbeat(data, thread, state, started_at=None):
    now = time.time()
    prev = read_heartbeat(data, thread) or {}
    # state_since marks first entry into this state and is preserved on
    # re-touch, so refreshing a heartbeat cannot extend coverage
    # forever (a confused agent touching "processing" in a loop).
    state_since = now
    if prev.get("state") == state:
        try:
            state_since = float(prev["state_since"])
        except (KeyError, TypeError, ValueError):
            state_since = now
    atomic_write_json(heartbeat_path(data, thread), {
        "thread_id": str(thread),
        "state": state,
        "pid": os.getpid(),
        "started_at": started_at or prev.get("started_at") or now,
        "state_since": state_since,
        "last_seen": now,
    })


def read_heartbeat(data, thread):
    try:
        hb = json.loads(heartbeat_path(data, thread).read_text())
        return hb if isinstance(hb, dict) else None
    except (OSError, ValueError):
        return None


def is_covered(data, thread, now=None):
    if not valid_thread(thread):
        return False
    hb = read_heartbeat(data, thread)
    if not hb:
        return False
    window = FRESH_WINDOWS.get(hb.get("state"))
    if window is None:
        return False
    now = now or time.time()
    try:
        last_seen = float(hb["last_seen"])
        # Processing coverage runs from first entry into the state, not
        # from the latest touch, so it cannot be refreshed forever.
        base = float(hb.get("state_since") or last_seen) \
            if hb.get("state") == "processing" else last_seen
    except (KeyError, TypeError, ValueError):
        return False
    if not (math.isfinite(last_seen) and math.isfinite(base)):
        return False
    if last_seen - now > 5 or base - now > 5:
        return False  # future-dated heartbeat (clock jump / crafted)
    return now - base <= window


_parse_cache = {}


def matching_jobs(data, thread):
    """Inbox jobs for this thread, oldest first. Unparseable files are
    skipped this cycle (re-read next poll), never a crash."""
    inbox = data / "inbox"
    found = []
    try:
        paths = sorted(inbox.glob("*.json"))
    except OSError:
        return found
    for p in paths:
        try:
            st = p.stat()
        except OSError:
            continue
        cached = _parse_cache.get(p.name)
        if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
            key, job_id = cached[2], cached[3]
        else:
            try:
                job = json.loads(p.read_text())
            except (OSError, ValueError):
                continue  # re-read next poll; may be mid-write
            key = session_key(job)
            job_id = job.get("job_id") or p.stem
            _parse_cache[p.name] = (st.st_mtime, st.st_size, key, job_id)
        if key == str(thread):
            found.append((st.st_mtime, p.name, job_id, p))
    found.sort()
    return found


def cmd_wait(args):
    data = Path(args.data)
    thread = str(args.thread)
    if not valid_thread(thread):
        print(json.dumps({"event": "bad_thread", "thread_id": thread}))
        return 2
    (data / "standby").mkdir(parents=True, exist_ok=True)
    lock_path = data / "standby" / f"{thread}.lock"
    lock_fh = open(lock_path, "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(json.dumps({"event": "already_running", "thread_id": thread}))
        return 4

    # Prune heartbeat files untouched for 30+ days (lock files stay;
    # unlinking a held lock would break single-instance).
    try:
        for old in (data / "standby").glob("*.json"):
            if time.time() - old.stat().st_mtime > 30 * 86400:
                old.unlink()
    except OSError:
        pass
    started = time.time()
    deadline = started + min(max(args.timeout, 0), 3600)
    poll = min(max(args.poll, 0.1), 30)
    last_beat = 0.0

    def on_signal(signum, _frame):
        try:
            write_heartbeat(data, thread, "stopped", started)
        except OSError:
            pass
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    while True:
        jobs = matching_jobs(data, thread)
        if jobs:
            _mtime, _name, job_id, path = jobs[0]
            write_heartbeat(data, thread, "job_found", started)
            print(json.dumps({
                "event": "job", "thread_id": thread, "job_id": str(job_id),
                "path": str(path), "queued": len(jobs),
                "waited_seconds": round(time.time() - started, 1),
            }))
            return 0
        now = time.time()
        if now >= deadline:
            write_heartbeat(data, thread, "idle_ended", started)
            print(json.dumps({"event": "idle_timeout", "thread_id": thread,
                              "waited_seconds": round(now - started, 1)}))
            return 3
        if now - last_beat >= HEARTBEAT_REFRESH or last_beat == 0.0:
            write_heartbeat(data, thread, "waiting", started)
            last_beat = now
        time.sleep(min(poll, max(deadline - now, 0)))


def cmd_touch(args):
    data = Path(args.data)
    if not valid_thread(args.thread):
        print(json.dumps({"event": "bad_thread", "thread_id": str(args.thread)}))
        return 2
    write_heartbeat(data, str(args.thread), args.state)
    print(json.dumps({"event": "touched", "thread_id": str(args.thread),
                      "state": args.state}))
    return 0


def cmd_check(args):
    data = Path(args.data)
    uncovered = 0
    inbox = data / "inbox"
    try:
        paths = sorted(inbox.glob("*.json"))
    except OSError:
        paths = []
    for p in paths:
        try:
            job = json.loads(p.read_text())
            key = session_key(job)
        except (OSError, ValueError):
            key = ""
        if not key or not is_covered(data, key):
            uncovered += 1
    print(uncovered)
    return 0


def cmd_status(args):
    data = Path(args.data)
    now = time.time()
    rows = []
    standby = data / "standby"
    if standby.is_dir():
        for p in sorted(standby.glob("*.json")):
            try:
                hb = json.loads(p.read_text())
            except (OSError, ValueError):
                rows.append({"thread_id": p.stem, "state": "corrupt"})
                continue
            if not isinstance(hb, dict):
                rows.append({"thread_id": p.stem, "state": "corrupt"})
                continue
            try:
                age = now - float(hb.get("last_seen") or 0)
                if not math.isfinite(age):
                    raise ValueError
            except (TypeError, ValueError):
                rows.append({"thread_id": p.stem, "state": "corrupt"})
                continue
            rows.append({
                "thread_id": str(hb.get("thread_id") or p.stem),
                "state": hb.get("state"),
                "age_seconds": round(age),
                "covered": is_covered(data, hb.get("thread_id") or p.stem, now),
            })
    print(json.dumps(rows, indent=2))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("wait", "touch", "check", "status"):
        p = sub.add_parser(name)
        p.add_argument("--data", required=True)
        if name in ("wait", "touch"):
            p.add_argument("--thread", required=True)
        if name == "wait":
            p.add_argument("--timeout", type=float, default=2700)
            p.add_argument("--poll", type=float, default=2)
        if name == "touch":
            p.add_argument("--state", required=True,
                           choices=["processing", "idle_ended"])
    args = ap.parse_args()
    return {"wait": cmd_wait, "touch": cmd_touch,
            "check": cmd_check, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
