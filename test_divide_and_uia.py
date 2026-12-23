import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cline_auto_continue as mod


def make_stub_worker(cfg_overrides=None):
    w = mod.Watcher.__new__(mod.Watcher) if hasattr(mod, "Watcher") else mod.ClineWatcher.__new__(mod.ClineWatcher)
    return w


def find_watcher_cls():
    for name in ("Watcher", "ClineWatcher", "AutoContinueWatcher", "MonitorWorker"):
        if hasattr(mod, name):
            return getattr(mod, name)
    for val in vars(mod).values():
        if isinstance(val, type) and hasattr(val, "_tick_headless") and hasattr(val, "_scan"):
            return val
    raise RuntimeError("Watcher class not found in cline_auto_continue")


WatcherCls = find_watcher_cls()


class TestDivideAndUia(unittest.TestCase):
    def _worker(self, **cfg_extra):
        w = WatcherCls.__new__(WatcherCls)
        w.hwnd = 123456
        w.cfg = {
            "workspace_dir": r"D:\Jobscraper-next",
            "headless_attach": True,
            "auto_continue": True,
            "dry_run": False,
            "max_concurrent_requests": 2,
            "divide_two_lanes": True,
            "second_lane_min_ram_mib": 900,
            "minimum_free_ram_mib": 650,
            "idle_quiet_s": 0,
            "scan_interval_s": 10,
            "goal": "Reach 10000",
            "goal_max_sends": 100,
        }
        w.cfg.update(cfg_extra)
        w.log = lambda msg, level="info": w._logs.append((level, msg))
        w._logs = []
        w.emit = lambda ev, data=None: w._emits.append((ev, data))
        w._emits = []
        w._headless_thread = None
        w._headless_proc = None
        w._aux_headless_thread = None
        w._aux_headless_proc = None
        w._headless_lock = threading.Lock()
        w._stop_event = threading.Event()
        w.run_deadline = None
        w.headless_claim = object()
        w.goal_sends = 0
        w.goal_sent = False
        w.goal_acknowledged = False
        w.limit_phrase = None
        w.limit_reset = None
        w.reset_at = None
        w.limit_seen_at = None
        w.retry_wait_until = 0.0
        w._aux_retry_wait_until = 0.0
        w.concurrent_cooldown_until = 0.0
        w.retry_count = 0
        w.network_retry_count = 0
        w.concurrent_retry_count = 0
        w.idle_since = time.monotonic() - 60
        w.free_ram_mib = 1500
        w._last_hidden_warn_at = 0.0
        w._throttled_logs = {}
        w._slot_held = False
        w._release_slot = lambda: None
        w._workspace_ok = lambda *a, **kw: True
        w._headless_ready = lambda: True
        w._ram_allows_action = lambda: w.free_ram_mib is None or w.free_ram_mib >= w.cfg["minimum_free_ram_mib"]
        w._run_supervisor_maintenance = lambda force_cleanup=False: None
        w._collect_supervisor_guidance = lambda txt="": ("", False)
        w._headless_cli = lambda: r"D:\Cline\cline-cli.exe"
        return w

    def test_scan_uia_incomplete_falls_back_to_headless(self):
        w = self._worker()
        class FakeUI:
            def snapshot(self):
                raise RuntimeError("Accessibility scan incomplete; no action taken")
        w.ui = FakeUI()
        reasons = []
        w._tick_headless = lambda r="detached": reasons.append(r)
        with mock.patch.object(mod, "claimed", return_value=False), \
             mock.patch.object(mod.user32, "IsWindow", return_value=True), \
             mock.patch.object(mod.user32, "IsWindowVisible", return_value=True), \
             mock.patch.object(mod.user32, "IsIconic", return_value=False), \
             mock.patch.object(mod, "is_window_cloaked", return_value=False, create=True):
            w._scan()
        self.assertEqual(reasons, ["uia_incomplete"])

    def test_scan_uia_tree_changed_falls_back_to_headless(self):
        w = self._worker()
        class FakeUI:
            def snapshot(self):
                raise RuntimeError("Accessibility tree changed; retry on next scan")
        w.ui = FakeUI()
        reasons = []
        w._tick_headless = lambda r="detached": reasons.append(r)
        with mock.patch.object(mod, "claimed", return_value=False), \
             mock.patch.object(mod.user32, "IsWindow", return_value=True), \
             mock.patch.object(mod.user32, "IsWindowVisible", return_value=True), \
             mock.patch.object(mod.user32, "IsIconic", return_value=False), \
             mock.patch.object(mod, "is_window_cloaked", return_value=False, create=True):
            w._scan()
        self.assertEqual(reasons, ["uia_changed"])

    def test_concurrent_slot_gate_lane_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            gate = mod._ConcurrentSlotGate(path=os.path.join(td, "slots.json"))
            with mock.patch.object(mod, "_pid_alive", return_value=True):
                ok0, c0 = gate.acquire(9999, 111, max_slots=2, reserve_external=0, lane=0)
                self.assertTrue((ok0, c0) == (True, 1))
                # External busy (Earlier running) blocks Lane 1 while Lane 0 stays valid
                ok_ext, c_ext = gate.acquire(9999, 111, max_slots=2, reserve_external=1, lane=1)
                self.assertFalse(ok_ext)
                self.assertEqual(c_ext, 2)
                # When External idle, Lane 1 acquires slot 2
                ok1, c1 = gate.acquire(9999, 111, max_slots=2, reserve_external=0, lane=1)
                self.assertTrue((ok1, c1) == (True, 2))
                gate.release(9999, 111, lane=1)
                ok_re, c_re = gate.acquire(9999, 111, max_slots=2, reserve_external=0, lane=1)
                self.assertTrue((ok_re, c_re) == (True, 2))
                gate.release_all(9999, 111)
                self.assertEqual(gate._read_pruned(time.time(), 900), {})

    def test_session_activity_reads_sessions_db_and_own_pids(self):
        with tempfile.TemporaryDirectory() as td:
            sdir = os.path.join(td, "sessions")
            dbdir = os.path.join(td, "db")
            os.makedirs(sdir)
            os.makedirs(dbdir)
            dbp = os.path.join(dbdir, "sessions.db")
            con = sqlite3.connect(dbp)
            con.execute(
                "CREATE TABLE sessions (session_id TEXT, source TEXT, pid INTEGER, status TEXT, cwd TEXT, workspace_root TEXT, updated_at TEXT)"
            )
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            # 1. Active desktop session in Earlier -> must count in other_busy_count
            con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)", ("sess_earlier", "desktop", 36888, "running", r"D:\Earlier", r"D:\Earlier", now_iso))
            # 2. Dead CLI session in Earlier -> must be ignored
            con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)", ("sess_dead", "cli", 55555, "running", r"D:\Earlier", r"D:\Earlier", now_iso))
            # 3. Own active headless CLI pid 77777 in Jobscraper-next -> must NOT set target_external_busy
            con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)", ("sess_own_cli", "cli", 77777, "running", r"D:\Jobscraper-next", r"D:\Jobscraper-next", now_iso))
            con.commit()
            con.close()

            with mock.patch.object(mod, "_pid_alive", side_effect=lambda p: p in (36888, 77777)):
                act = mod.session_activity_for_workspace(r"D:\Jobscraper-next", sessions_dir=sdir, own_pids={77777}, sessions_db_path=dbp)
            self.assertEqual(act["other_busy_count"], 1)
            self.assertEqual(act["other_sessions"], ["sess_earlier"])
            self.assertFalse(act["target_busy"])
            self.assertFalse(act["target_external_busy"])
            self.assertEqual(act["target_own_cli_count"], 1)

    def test_can_divide_two_lanes_gating(self):
        w = self._worker()
        idle_act = {"other_busy_count": 0, "target_external_busy": False, "target_desktop_busy": False}
        self.assertTrue(w._can_divide_two_lanes(idle_act))
        self.assertFalse(w._can_divide_two_lanes({"other_busy_count": 1, "target_external_busy": False, "target_desktop_busy": False}))
        self.assertFalse(w._can_divide_two_lanes({"other_busy_count": 0, "target_external_busy": True, "target_desktop_busy": True}))
        w.free_ram_mib = 800
        self.assertFalse(w._can_divide_two_lanes(idle_act))
        w.free_ram_mib = 950
        self.assertTrue(w._can_divide_two_lanes(idle_act))
        w.concurrent_cooldown_until = time.monotonic() + 60
        self.assertFalse(w._can_divide_two_lanes(idle_act))

    def test_prompt_contains_divide_lane_and_ops_status(self):
        p = mod.build_headless_prompt(
            {"goal": "Reach 10000", "message": "Loop"},
            lane_info={"lane": 1, "total_lanes": 2, "ats": "ashby,smartrecruiters,breezy", "claim_owner": "headless-lane-2"},
        )
        self.assertIn("2-DIVIDE LANE 2/2", p)
        self.assertIn("--ats ashby,smartrecruiters,breezy", p)
        self.assertIn("--claim-owner headless-lane-2", p)
        self.assertIn("ops-status.mjs", p)
        self.assertIn("STOP_AUTOAPPLY.flag", p)

    def test_handle_send_focus_cap_falls_back_to_headless_instead_of_stopping(self):
        import queue
        w = self._worker(max_focus_deferrals=3, network_probe_on_send=False)
        w.focus_deferrals = 2
        w.pending_send = False
        w.pending_since = None
        w.focus_retry_at = 0.0
        w.state = WatcherCls.MONITORING
        w.claim = object()
        w.cmds = queue.Queue()
        w.ui = mock.MagicMock()
        w.ui.snapshot.return_value = object()
        w.ui.webview_root.return_value = object()
        w.ui.send.side_effect = mod.BeforeWriteDeferred("VS Code is not foreground")
        fallback_calls = []
        stopped = []
        w._tick_headless = lambda r="detached": fallback_calls.append(r)
        w._stop_watching = lambda: stopped.append(True)
        fake_state = mock.MagicMock(
            prompt=mock.MagicMock(), busy=False, approve=None, resume=None, retry=None,
            limit_phrase="", context_phrase=""
        )
        with mock.patch.object(mod, "read_state", return_value=fake_state), \
             mock.patch.object(mod, "last_assistant_text", return_value=""):
            res = w._send_message()
        self.assertFalse(res)
        self.assertEqual(stopped, [])
        self.assertEqual(fallback_calls, ["focus_blocked"])
        self.assertEqual(w.focus_deferrals, 0)

    def test_ui_stall_stop_focus_error_delegates_to_headless(self):
        import queue
        w = self._worker(max_busy_minutes=8, idle_quiet_s=20)
        w.state = WatcherCls.MONITORING
        w.claim = object()
        w.cmds = queue.Queue()
        w.busy_since = time.monotonic() - 600
        w.busy_tail = "thinking..."
        w.focus_retry_at = 0.0
        w.pending_send = False
        w.ui = mock.MagicMock()
        w.ui.snapshot.return_value = object()
        doc = mock.MagicMock()
        doc.walk.return_value = []
        w.ui.webview_root.return_value = doc
        w.ui.click.side_effect = RuntimeError("VS Code is not foreground")
        fallback_calls = []
        w._tick_headless = lambda r="detached": fallback_calls.append(r)
        fake_state = mock.MagicMock(
            prompt=mock.MagicMock(), busy=True, approve=None, resume=None, retry=None,
            limit_phrase="", context_phrase="", context_pct=14, status_running=True
        )
        with mock.patch.object(mod, "claimed", return_value=False), \
             mock.patch.object(mod.user32, "IsWindow", return_value=True), \
             mock.patch.object(mod.user32, "IsWindowVisible", return_value=True), \
             mock.patch.object(mod.user32, "IsIconic", return_value=False), \
             mock.patch.object(mod, "is_window_cloaked", return_value=False, create=True), \
             mock.patch.object(mod, "read_state", return_value=fake_state), \
             mock.patch.object(mod, "last_assistant_text", return_value="thinking..."), \
             mock.patch.object(mod, "active_chat_left", return_value=0), \
             mock.patch.object(mod, "in_active_pane", return_value=True), \
             mock.patch.object(mod, "button_by_names", return_value=mock.MagicMock()):
            w._scan()
        self.assertEqual(fallback_calls, ["ui_stalled"])

    def test_run_headless_429_concurrency_sets_cooldown_without_burn_retries(self):
        w = self._worker()
        fake_proc = mock.MagicMock()
        fake_proc.pid = 42424
        fake_proc.stdout = ['{"type":"error","message":"Too many concurrent requests (limit: 2)"}\n']
        fake_proc.stderr = []
        fake_proc.wait.return_value = 1
        fake_proc.poll.return_value = 1
        with mock.patch.object(mod.subprocess, "Popen", return_value=fake_proc):
            w._run_headless_process(r"D:\Cline\cline-cli.exe", r"D:\Jobscraper-next", "prompt", "host_minimized", lane=1)
        self.assertEqual(w.retry_count, 0)
        self.assertEqual(w.concurrent_retry_count, 1)
        self.assertGreater(w.concurrent_cooldown_until, time.monotonic() + 60)
        self.assertGreater(w._aux_retry_wait_until, time.monotonic() + 30)


if __name__ == "__main__":
    unittest.main()
