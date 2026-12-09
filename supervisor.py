"""Opt-in process watchdog. Restarts only its own panel, always idle.
No Cline process termination, synthetic input, or automatic re-arming."""
import json
import math
import random
import sqlite3
from contextlib import contextmanager, closing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid


class HeartbeatWriter:
    def __init__(self, path=None, token="", clock=time.monotonic):
        self.path = Path(path) if path else None
        self.token = token
        self.clock = clock
        self.last = -1e9
        self.state = None

    @classmethod
    def from_environment(cls):
        return cls(os.environ.get("CLINE_WATCHER_HEARTBEAT"), os.environ.get("CLINE_WATCHER_TOKEN", ""))

    def write(self, state, force=False):
        if not self.path or not self.token:
            return
        now = self.clock()
        if not force and state == self.state and now-self.last < 2:
            return
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps({"token": self.token, "pid": os.getpid(), "at": now, "state": state}), encoding="utf-8")
            os.replace(tmp, self.path)
            self.last, self.state = now, state
        except OSError:
            # Missing heartbeat is deliberately treated as unavailable by supervisor.
            return


def read_heartbeat(path, token, pid, now):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        if value["token"] != token or value["pid"] != pid or value["state"] not in ("alive", "stalled", "closing"):
            return None
        if type(value["at"]) not in (int, float) or not 0 <= now-value["at"] <= 30:
            return None
        return value["state"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def restart_decision(exit_code, state, age, seen, max_missing=30, startup=60):
    if state == "closing":
        return "exit" if exit_code is not None else "wait_close"
    if exit_code == 0:
        return "exit"
    if exit_code is not None or state == "stalled":
        return "restart"
    if state == "alive":
        return "wait"
    return "restart" if age >= (max_missing if seen else startup) else "wait"


def terminate_owned_child(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


class RestartBudget:
    """Persist automatic restart allowance across supervisor processes.
    This does not authorize reattaching to a conversation or clearing intent.
    """
    def __init__(self, path, clock=time.time, cap=3, window=1800):
        self.path = path
        self.clock = clock
        self.cap = cap
        self.window = window

    def reserve(self):
        now = self.clock()
        if not math.isfinite(now) or now < 0:
            return False
        try:
            db = sqlite3.connect(self.path, timeout=1)
            try:
                db.executescript("CREATE TABLE IF NOT EXISTS restart_events(at REAL NOT NULL);"
                                 "CREATE TABLE IF NOT EXISTS restart_clock(id INTEGER PRIMARY KEY CHECK(id=1), at REAL NOT NULL);")
                db.execute("BEGIN IMMEDIATE")
                previous = db.execute("SELECT at FROM restart_clock WHERE id=1").fetchone()
                if previous is not None and now < previous[0]:
                    db.rollback()
                    return False
                db.execute("DELETE FROM restart_events WHERE at <= ?", (now - self.window,))
                count = db.execute("SELECT COUNT(*) FROM restart_events").fetchone()[0]
                if count >= self.cap:
                    db.rollback()
                    return False
                db.execute("INSERT INTO restart_events(at) VALUES(?)", (now,))
                db.execute("INSERT INTO restart_clock(id,at) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET at=excluded.at", (now,))
                db.commit()
                return True
            finally:
                db.close()
        except sqlite3.Error:
            return False


@contextmanager
def supervisor_owner(path):
    """A separate SQLite lock is held for the lifetime of this supervisor."""
    db = sqlite3.connect(path, timeout=0)
    try:
        db.execute("BEGIN IMMEDIATE")
        yield
    finally:
        db.close()


class PanelLaunchJournal:
    """A supervisor crash must not authorize a second potentially active panel."""
    def __init__(self, path):
        self.path = path

    def reserve(self, token):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS panel_launch(id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            return db.execute("INSERT OR IGNORE INTO panel_launch VALUES(1,?)", (token,)).rowcount == 1

    def settle(self, token, child):
        # Only the original Popen handle can demonstrate exit in this process.
        # A missing/reused PID is not a recovery authorization.
        if child.poll() is None:
            return False
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            return db.execute("DELETE FROM panel_launch WHERE id=1 AND token=?", (token,)).rowcount == 1


def restart_delay(attempt, sample):
    if type(attempt) is not int or attempt < 0 or not 0 <= sample <= 1:
        raise ValueError("Invalid backoff inputs")
    return min(30, 5 * (2 ** min(attempt, 3)) * (0.8 + 0.4 * sample))


def main():
    root = Path(__file__).resolve().parent
    budget = RestartBudget(root / "cline_supervisor.sqlite")
    try:
        with supervisor_owner(root / "cline_supervisor_owner.sqlite"):
            return supervise(root, budget, PanelLaunchJournal(root / "cline_supervisor_panel.sqlite"))
    except sqlite3.Error:
        print("Supervisor ownership unavailable; not opening another panel.", flush=True)
        return 1


def supervise(root, budget, journal):
    with tempfile.TemporaryDirectory(prefix="cline-watcher-") as tmp:
        path = Path(tmp) / "heartbeat.json"
        for attempt in range(4):
            token = uuid.uuid4().hex
            env = dict(os.environ, CLINE_WATCHER_HEARTBEAT=str(path), CLINE_WATCHER_TOKEN=token)
            if not journal.reserve(token):
                print("Prior panel launch unresolved; inspect the old panel and Cline before manual reconciliation.", flush=True)
                return 1
            child = subprocess.Popen([sys.executable, str(root/"cline_auto_continue.py")], cwd=root, env=env)
            started = last_seen = time.monotonic()
            seen = closing = False
            try:
                while True:
                    now = time.monotonic()
                    state = read_heartbeat(path, token, child.pid, now)
                    if state == "alive":
                        seen, last_seen = True, now
                    if state == "closing":
                        if not closing:
                            closing = True
                            close_started = now
                        if now-close_started >= 15:
                            terminate_owned_child(child)
                            return 0
                    decision = restart_decision(child.poll(), "closing" if closing else state,
                                                now-(last_seen if seen else started), seen)
                    if decision == "exit":
                        return 0
                    if decision == "restart":
                        print("Watcher unavailable; reopening its panel IDLE. Inspect Cline before pressing Start.", flush=True)
                        terminate_owned_child(child)
                        break
                    time.sleep(1)
            except KeyboardInterrupt:
                terminate_owned_child(child)
                return 130
            finally:
                if child.poll() is None:
                    terminate_owned_child(child)
                if not journal.settle(token, child):
                    raise RuntimeError("Panel exit not durably settled; no restart")
            if attempt < 3:
                if not budget.reserve():
                    print("Durable restart allowance unavailable or exhausted; stopping idle-panel recovery.", flush=True)
                    return 1
                time.sleep(restart_delay(attempt, random.random()))
        print("Watcher restart cap reached. Cline was not stopped or re-armed.", flush=True)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
