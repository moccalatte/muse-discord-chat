#!/usr/bin/env python3
"""Tests for standby_wait.py — deterministic wait/check for standby agents.

Run: python3 test_standby.py
Exit 0 = all pass.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "standby_wait.py"
FAILURES = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok   {name}")
    else:
        print(f"FAIL {name} {detail}")
        FAILURES.append(name)


def make_data(tmp):
    data = Path(tmp) / "data"
    (data / "inbox").mkdir(parents=True)
    (data / "standby").mkdir(parents=True)
    return data


def write_job(data, job_id, thread_id=None, channel_id=None, raw=None):
    p = data / "inbox" / f"{job_id}.json"
    if raw is not None:
        p.write_text(raw)
    else:
        p.write_text(json.dumps({
            "job_id": job_id, "kind": "thread_msg", "command": None,
            "content": "hello", "thread_id": thread_id,
            "channel_id": channel_id,
        }))
    return p


def run_wait(data, thread, timeout=3, poll=0.2):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "wait", "--data", str(data),
         "--thread", str(thread), "--timeout", str(timeout),
         "--poll", str(poll)],
        capture_output=True, text=True, timeout=30)


def run_check(data):
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "check", "--data", str(data)],
        capture_output=True, text=True, timeout=30)
    return r


def heartbeat(data, thread, state, age=0):
    p = data / "standby" / f"{thread}.json"
    p.write_text(json.dumps({
        "thread_id": str(thread), "state": state, "pid": 123,
        "started_at": time.time() - age - 10,
        "last_seen": time.time() - age,
    }))
    return p


def main():
    # 1. Job already present for the thread -> immediate return, exit 0.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        write_job(data, "111", thread_id=999, channel_id=999)
        t0 = time.time()
        r = run_wait(data, 999)
        check("present job returns fast", r.returncode == 0 and time.time() - t0 < 2,
              f"rc={r.returncode} out={r.stdout} err={r.stderr}")
        out = json.loads(r.stdout)
        check("present job payload", out["event"] == "job" and out["job_id"] == "111")
        hb = json.loads((data / "standby" / "999.json").read_text())
        check("heartbeat job_found", hb["state"] == "job_found")

    # 2. Job for another thread is ignored -> idle timeout exit 3.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        write_job(data, "222", thread_id=555, channel_id=555)
        r = run_wait(data, 999, timeout=1)
        check("other thread ignored", r.returncode == 3, f"rc={r.returncode}")
        hb = json.loads((data / "standby" / "999.json").read_text())
        check("heartbeat idle_ended", hb["state"] == "idle_ended")

    # 3. Job arriving while waiting wakes the waiter.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)

        def later():
            time.sleep(0.6)
            write_job(data, "333", thread_id=999, channel_id=999)
        threading.Thread(target=later).start()
        t0 = time.time()
        r = run_wait(data, 999, timeout=5)
        check("arriving job wakes", r.returncode == 0 and time.time() - t0 < 3,
              f"rc={r.returncode} dt={time.time()-t0:.1f}")

    # 4. DM job: thread_id null, channel_id is the session key.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        write_job(data, "444", thread_id=None, channel_id=777)
        r = run_wait(data, 777)
        check("dm channel key matches", r.returncode == 0, f"rc={r.returncode}")

    # 5. Malformed job does not crash the waiter; fixed file then matches.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        p = write_job(data, "555", raw="{not json")

        def fix():
            time.sleep(0.6)
            p.write_text(json.dumps({"job_id": "555", "thread_id": 999,
                                     "channel_id": 999}))
        threading.Thread(target=fix).start()
        r = run_wait(data, 999, timeout=5)
        check("malformed then fixed", r.returncode == 0, f"rc={r.returncode} err={r.stderr}")

    # 6. Single instance: second waiter for same thread exits 4.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        first = subprocess.Popen(
            [sys.executable, str(SCRIPT), "wait", "--data", str(data),
             "--thread", "999", "--timeout", "5", "--poll", "0.2"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.8)
        r = run_wait(data, 999, timeout=2)
        check("second waiter rejected", r.returncode == 4, f"rc={r.returncode} out={r.stdout}")
        # A different thread may wait concurrently.
        other = subprocess.Popen(
            [sys.executable, str(SCRIPT), "wait", "--data", str(data),
             "--thread", "888", "--timeout", "1", "--poll", "0.2"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, _ = other.communicate(timeout=10)
        check("other thread waiter allowed", other.returncode == 3,
              f"rc={other.returncode}")
        first.terminate()
        first.wait(timeout=10)
        # Lock released after first exits: a new waiter can run.
        r = run_wait(data, 999, timeout=1)
        check("lock released after exit", r.returncode == 3, f"rc={r.returncode}")

    # 7. Oldest matching job first; queued count reported.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        write_job(data, "601", thread_id=999, channel_id=999)
        time.sleep(0.05)
        write_job(data, "602", thread_id=999, channel_id=999)
        r = run_wait(data, 999)
        out = json.loads(r.stdout)
        check("oldest first + queued", out["job_id"] == "601" and out["queued"] == 2,
              f"out={out}")

    # 8. check: coverage decisions.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        check("check empty inbox", run_check(data).stdout.strip() == "0")
        write_job(data, "701", thread_id=999, channel_id=999)
        check("check no heartbeat uncovered", run_check(data).stdout.strip() == "1")
        heartbeat(data, 999, "waiting", age=5)
        check("check fresh waiting covered", run_check(data).stdout.strip() == "0")
        heartbeat(data, 999, "waiting", age=120)
        check("check stale waiting uncovered", run_check(data).stdout.strip() == "1")
        heartbeat(data, 999, "job_found", age=30)
        check("check fresh job_found covered", run_check(data).stdout.strip() == "0")
        heartbeat(data, 999, "job_found", age=300)
        check("check stale job_found uncovered", run_check(data).stdout.strip() == "1")
        heartbeat(data, 999, "processing", age=120)
        check("check fresh processing covered", run_check(data).stdout.strip() == "0")
        heartbeat(data, 999, "processing", age=3600)
        check("check stale processing uncovered", run_check(data).stdout.strip() == "1")
        heartbeat(data, 999, "idle_ended", age=1)
        check("check idle_ended uncovered", run_check(data).stdout.strip() == "1")
        # Malformed job is always uncovered (cold worker / cron handles it).
        write_job(data, "702", raw="{broken")
        heartbeat(data, 999, "waiting", age=1)
        check("check malformed uncovered", run_check(data).stdout.strip() == "1")
        # Corrupt heartbeat counts as uncovered, never crashes.
        (data / "standby" / "999.json").write_text("{corrupt")
        check("check corrupt heartbeat uncovered",
              run_check(data).stdout.strip() == "2")

    # 9. touch updates heartbeat state.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "touch", "--data", str(data),
             "--thread", "999", "--state", "processing"],
            capture_output=True, text=True, timeout=30)
        hb = json.loads((data / "standby" / "999.json").read_text())
        check("touch processing", r.returncode == 0 and hb["state"] == "processing")

    # 10. Wait output never contains job content.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        p = data / "inbox" / "801.json"
        p.write_text(json.dumps({"job_id": "801", "thread_id": 999,
                                 "channel_id": 999,
                                 "content": "SECRET-CONTENT-MARKER"}))
        r = run_wait(data, 999)
        check("no content in output", "SECRET-CONTENT-MARKER" not in r.stdout)

    # 11. Path traversal via --thread is rejected, state files untouched.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        victim = data / "sidechat_map.json"
        victim.write_text('{"keep": true}')
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "touch", "--data", str(data),
             "--thread", "../sidechat_map", "--state", "processing"],
            capture_output=True, text=True, timeout=30)
        check("traversal touch rejected",
              r.returncode == 2 and victim.read_text() == '{"keep": true}',
              f"rc={r.returncode}")
        r = run_wait(data, "../sessions", timeout=1)
        check("traversal wait rejected", r.returncode == 2, f"rc={r.returncode}")
        # Crafted job with traversal thread_id counts uncovered, no crash.
        write_job(data, "901", raw=json.dumps(
            {"job_id": "901", "thread_id": "../sent_ledger"}))
        check("crafted job uncovered", run_check(data).stdout.strip() == "1")

    # 12. Re-touching processing cannot extend coverage forever.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        write_job(data, "902", thread_id=999, channel_id=999)
        heartbeat(data, 999, "processing", age=1)
        hb_path = data / "standby" / "999.json"
        hb = json.loads(hb_path.read_text())
        hb["state_since"] = time.time() - 400  # entered processing long ago
        hb_path.write_text(json.dumps(hb))
        check("old processing uncovered despite fresh touch",
              run_check(data).stdout.strip() == "1")
        subprocess.run(
            [sys.executable, str(SCRIPT), "touch", "--data", str(data),
             "--thread", "999", "--state", "processing"],
            capture_output=True, text=True, timeout=30)
        check("re-touch does not extend processing",
              run_check(data).stdout.strip() == "1")
        # touch cannot claim "waiting" (only the wait script may).
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "touch", "--data", str(data),
             "--thread", "999", "--state", "waiting"],
            capture_output=True, text=True, timeout=30)
        check("touch waiting rejected", r.returncode != 0)

    # 13. Future / Infinity heartbeat is uncovered; status never crashes.
    with tempfile.TemporaryDirectory() as tmp:
        data = make_data(tmp)
        write_job(data, "903", thread_id=999, channel_id=999)
        (data / "standby" / "999.json").write_text(
            '{"thread_id": "999", "state": "waiting", "last_seen": Infinity}')
        check("infinity heartbeat uncovered", run_check(data).stdout.strip() == "1")
        heartbeat(data, 999, "waiting", age=-3600)
        check("future heartbeat uncovered", run_check(data).stdout.strip() == "1")
        (data / "standby" / "999.json").write_text(
            '{"thread_id": "999", "state": "waiting", "last_seen": "soon"}')
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "status", "--data", str(data)],
            capture_output=True, text=True, timeout=30)
        check("status survives corrupt types", r.returncode == 0,
              f"rc={r.returncode} err={r.stderr}")

    # 14. Hook integration: covered job stays silent, uncovered wakes.
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        gw = home / "workspace" / "discord" / "gateway"
        data = gw / "data"
        (data / "inbox").mkdir(parents=True)
        (data / "processing").mkdir(parents=True)
        (data / "standby").mkdir(parents=True)
        (gw / "standby_wait.py").write_text(SCRIPT.read_text())
        runtime = home / "runtime.sh"
        runtime.write_text(
            'log() { echo "LOG $*"; }\n'
            'wake() { echo "WAKE $*"; }\n'
            'silent() { echo "SILENT $*"; }\n')
        write_job(data, "904", thread_id=999, channel_id=999)
        heartbeat(data, 999, "waiting", age=1)
        env = dict(os.environ, HOME=str(home),
                   HATCH_HOOK_RUNTIME=str(runtime))
        hook = HERE / "hooks" / "discord-inbox-watch.sh"
        r = subprocess.run(["bash", str(hook)], capture_output=True,
                           text=True, timeout=30, env=env)
        check("hook silent when covered", "SILENT inbox covered by standby" in r.stdout,
              f"out={r.stdout} err={r.stderr}")
        (data / "standby" / "999.json").unlink()
        r = subprocess.run(["bash", str(hook)], capture_output=True,
                           text=True, timeout=30, env=env)
        check("hook wakes when uncovered", "WAKE" in r.stdout,
              f"out={r.stdout} err={r.stderr}")

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURES: {FAILURES}")
        return 1
    print("all standby tests pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())
