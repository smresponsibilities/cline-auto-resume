"""Opt-in process watchdog. Restarts only its own panel, always idle.
No Cline process termination, synthetic input, or automatic re-arming."""
import json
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


def main():
    root = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="cline-watcher-") as tmp:
        path = Path(tmp) / "heartbeat.json"
        for attempt in range(4):
            token = uuid.uuid4().hex
            env = dict(os.environ, CLINE_WATCHER_HEARTBEAT=str(path), CLINE_WATCHER_TOKEN=token)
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
            if attempt < 3:
                time.sleep(min(30, 5*(attempt+1)))
        print("Watcher restart cap reached. Cline was not stopped or re-armed.", flush=True)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
