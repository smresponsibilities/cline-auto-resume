# -*- coding: utf-8 -*-
"""Unit & Tk GUI tests for 2-tab Cline/Dot UI, single Dot @ 20m, draft match fix, and Night Mode self-repair."""

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cline_auto_continue as mod
import dots_and_night as dn


class TestTwoTabsSingleDotAndNightMode(unittest.TestCase):
    def test_single_dot_cap_and_20m_default(self):
        with tempfile.TemporaryDirectory() as td:
            paths = dn.clamp_dots_slot_paths(td, ["chatgpt_dots_config.json", "b.json", "c.json"], max_lanes=5)
            self.assertEqual(len(paths), 1)
            self.assertEqual(dn.MAX_DOTS_LANES, 1)
            self.assertEqual(dn.DOTS_DEFAULT_IDLE_S, 1200)
            self.assertEqual(mod.chatgpt_dots_options()["idle_quiet_s"], 1200)
            self.assertEqual(mod.chatgpt_dots_options()["chatgpt_dots_max_lanes"], 1)

    def test_assign_single_chatgpt_window_excludes_cline(self):
        wins = [
            (101, "Cline Desktop — Jobscraper-next", (0, 0, 800, 600)),
            (102, "ChatGPT / Dots — Dot", (0, 0, 800, 600)),
            (103, "ChatGPT / Dots (Web) — Other", (0, 0, 800, 600)),
        ]
        with mock.patch.object(mod, "claimed", return_value=False):
            assigned = dn.assign_distinct_chatgpt_windows(wins, mod, max_lanes=3)
        self.assertEqual([h for h, _ in assigned], [102])

    def test_drafts_match_handles_prosemirror_markdown_strips(self):
        exp = "Work on `smresponsibilities/clickless` and **Separately** now with full test coverage across repo files."
        # ProseMirror renders backticks and ** into styled nodes, dropping delimiters in UIA readback.
        obs = "Work on smresponsibilities/clickless and Separately now with full test coverage across repo files."
        self.assertTrue(mod._drafts_match(obs, exp))
        self.assertFalse(mod._drafts_match("Completely different unrelated draft text here", exp))

    def test_night_guardian_restart_and_user_stop_decisions(self):
        now = 1000.0
        self.assertEqual(dn.evaluate_guardian_step({"night_mode": False, "user_stopped": False}, now=now, is_pid_alive=lambda p: False)[0], "exit")
        self.assertEqual(dn.evaluate_guardian_step({"night_mode": True, "user_stopped": True}, now=now, is_pid_alive=lambda p: False)[0], "exit")
        act, _ = dn.evaluate_guardian_step(
            {"night_mode": True, "user_stopped": False, "pid": 42, "heartbeat_at": now - 5},
            now=now, is_pid_alive=lambda p: p == 42, grace_s=35, cooldown_s=15,
        )
        self.assertEqual(act, "wait")
        act2, r2 = dn.evaluate_guardian_step(
            {"night_mode": True, "user_stopped": False, "pid": 42, "heartbeat_at": now - 5},
            now=now, is_pid_alive=lambda p: False, grace_s=35, cooldown_s=15,
        )
        self.assertEqual((act2, r2), ("restart", "process_dead"))
        act3, r3 = dn.evaluate_guardian_step(
            {"night_mode": True, "user_stopped": False, "pid": 42, "heartbeat_at": now - 50},
            now=now, is_pid_alive=lambda p: p == 42, grace_s=35, cooldown_s=15,
        )
        self.assertEqual(act3, "restart")
        self.assertIn("heartbeat_stale", r3)
        act4, r4 = dn.evaluate_guardian_step(
            {"night_mode": True, "user_stopped": False, "pid": 42, "heartbeat_at": now - 5, "last_restart_at": now - 4},
            now=now, is_pid_alive=lambda p: False, grace_s=35, cooldown_s=15,
        )
        self.assertEqual((act4, r4), ("wait", "restart_cooldown"))

    def test_run_night_guardian_loop_restarts_then_exits_on_stop(self):
        with tempfile.TemporaryDirectory() as td:
            st_path = os.path.join(td, "night_mode_state.json")
            dn.write_night_state(st_path, {
                "night_mode": True,
                "user_stopped": False,
                "pid": 9999,
                "config_path": os.path.join(td, "cfg.json"),
                "heartbeat_at": time.time() - 5,
            })
            spawned = []

            def fake_spawn(cmd, reason):
                spawned.append((cmd, reason))
                st = dn.read_night_state(st_path)
                st["user_stopped"] = True
                dn.write_night_state(st_path, st)

            with mock.patch.object(dn.time, "sleep", return_value=None):
                exit_reason = dn.run_night_guardian(
                    r"D:\cline-auto-resume\cline_auto_continue.py",
                    os.path.join(td, "cfg.json"),
                    st_path,
                    pid_alive_fn=lambda p: False,
                    kill_pid_fn=lambda p: None,
                    spawn_fn=fake_spawn,
                    poll_s=0.01,
                    grace_s=35,
                    cooldown_s=1,
                    max_ticks=5,
                )
            self.assertEqual(exit_reason, "night_mode_disabled_or_user_stopped")
            self.assertEqual(len(spawned), 1)
            self.assertIn("--night-resume", spawned[0][0])

    def test_cli_parse_new_tabs_and_night_flags(self):
        parsed = mod._parse_cli_args(["--tab", "dots", "--night-guardian", "--target-pid", "4321", "--night-resume"])
        self.assertEqual(parsed["tab"], "dots")
        self.assertTrue(parsed["night_guardian"])
        self.assertEqual(parsed["target_pid"], 4321)
        self.assertTrue(parsed["night_resume"])

    def test_single_dot_config_has_20m_3_helpers_no_instant_clutter(self):
        base = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(base, "chatgpt_dots_config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertIn(data["idle_quiet_s"], (600, 1200))
        self.assertEqual(data["host_mode"], "chatgpt")
        self.assertEqual(data["chatgpt_dots_max_lanes"], 1)
        self.assertFalse(data["pause_on_low_ram"])
        self.assertTrue(data["restore_minimized_when_idle"])
        msg_low = data["message"].lower()
        self.assertTrue(
            "3 parallel helpers" in msg_low
            or "3 gpt-6.2 astra ultra helpers" in msg_low
            or "three of the same gpt-6.2 astra ultra helpers" in msg_low
            or "gpt-6.2 astra ultra" in msg_low
        )
        has_explicit_tracks = all(k in msg_low for k in ("clickless", "omniscrobbler", "separately", "buypeetal"))
        has_active_projects_directive = (
            ("advance the active projects" in msg_low and "existing draft" in msg_low)
            or ("clickless" in msg_low and "omniscrobbler" in msg_low and "androidmocks" in msg_low)
        )
        self.assertTrue(has_explicit_tracks or has_active_projects_directive)
        self.assertIn("jobscraper", msg_low)
        self.assertLess(len(data["message"]), 3500)
        self.assertNotIn("6 instant", msg_low)

    def test_gui_two_tabs_single_dot_and_night_repair(self):
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "chatgpt_dots_config.json")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"host_mode": "chatgpt", "idle_quiet_s": 1200, "goal": "Single Dot Goal", "message": "Single Dot Msg"}, f)
            cfg = dict(mod.DEFAULT_CONFIG)
            cfg.update({
                "auto_start": False,
                "monitor_chrome": False,
                "_disable_guardian_spawn": True,
                "dots_slot_configs": [sp],
                "night_mode": False,
            })
            orig_cfg_path = mod.CONFIG_PATH
            orig_base = mod.BASE_DIR
            mod.CONFIG_PATH = os.path.join(td, "main_cfg.json")
            mod.BASE_DIR = td
            try:
                app = mod.App(cfg)
                app.withdraw()
                try:
                    self.assertEqual(len(app.notebook.tabs()), 2)
                    self.assertEqual(len(app.dots_panel.lanes), 1)
                    self.assertEqual(app.dots_panel.lane_widgets[0]["idle_var"].get(), "1200")

                    chat_wins = [
                        (2001, "ChatGPT / Dots — Dot1", (0, 0, 800, 600)),
                        (2002, "ChatGPT / Dots — Other", (0, 0, 800, 600)),
                    ]
                    with mock.patch.object(mod, "enum_vscode_windows", return_value=chat_wins), \
                         mock.patch.object(mod, "claimed", return_value=False):
                        assigned_cnt = app.dots_panel.auto_assign_windows()
                    self.assertEqual(assigned_cnt, 1)

                    app.night_mode_var.set(True)
                    app._toggle_night_mode()
                    st_on = dn.read_night_state(dn.night_state_path(td))
                    self.assertTrue(st_on["night_mode"])
                    self.assertFalse(st_on["user_stopped"])

                    def _collect_btn_texts(widget):
                        out = []
                        try:
                            if widget.winfo_class() in ("Button", "TButton"):
                                out.append(widget.cget("text"))
                        except Exception:
                            pass
                        for ch in widget.winfo_children():
                            out.extend(_collect_btn_texts(ch))
                        return out

                    all_btns = _collect_btn_texts(app)
                    self.assertIn("Open Cline", all_btns)
                    self.assertIn("Open ChatGPT/Dot", all_btns)
                    self.assertIn("Close Apps", all_btns)

                    ln0 = app.dots_panel.lanes[0]
                    ln0.expected_active = True
                    ln0.user_stopped = False
                    ln0.selected_hwnd = 2001
                    ln0.last_action = "stopped"
                    ln0.worker.state = ln0.worker.IDLE
                    with mock.patch.object(ln0, "start_watching", return_value=True) as restart_mock:
                        app.dots_panel.poll(night_mode=True)
                        self.assertGreater(ln0.repair_scheduled_at, 0.0)
                        ln0.repair_scheduled_at = time.monotonic() - 1.0
                        app.dots_panel.poll(night_mode=True)
                        restart_mock.assert_called_once_with(2001)

                    app.night_mode_var.set(False)
                    app._toggle_night_mode()
                    st_off = dn.read_night_state(dn.night_state_path(td))
                    self.assertFalse(st_off["night_mode"])
                    self.assertTrue(st_off["user_stopped"])
                finally:
                    app.on_close()
            finally:
                mod.CONFIG_PATH = orig_cfg_path
                mod.BASE_DIR = orig_base

    def test_cline_supervisor_config_lean_timeout_and_pre_maintenance(self):
        base = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(base, "cline_auto_continue_config.json"), "r", encoding="utf-8") as f:
            ccfg = json.load(f)
        self.assertEqual(ccfg["host_mode"], "cline")
        self.assertLessEqual(ccfg["headless_turn_timeout_s"], 450)
        self.assertEqual(ccfg["max_concurrent_requests"], 2)
        self.assertIn("Supervisor ALREADY handles", ccfg["message"])

    def test_run_chatgpt_dots_bat_keeps_tab1_on_cline_jobscraper(self):
        base = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(base, "run-chatgpt-dots.bat"), "r", encoding="utf-8") as f:
            bat = f.read()
        self.assertIn("--tab dots", bat)
        self.assertIn("Jobscraper-next", bat)
        self.assertNotIn("--mode chatgpt", bat)

    def test_handover_after_5_sends_and_app_launch_close_helpers(self):
        base = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(base, "cline_auto_continue_config.json"), "r", encoding="utf-8") as f:
            ccfg = json.load(f)
        self.assertEqual(ccfg.get("handover_after_sends"), 5)

        # Prompt-cap rotation in MonitorWorker._scan after 5 sends
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = dict(mod.DEFAULT_CONFIG)
        w.cfg.update({"host_mode": "cline", "auto_handover": True, "handover_after_sends": 5, "dry_run": False})
        w.hwnd = 12345
        w.claim = object()
        w._headless_thread = None
        w.handover_active = False
        w.focus_retry_at = 0.0
        w.pending_send = False
        w.pending_since = None
        w.wrong_workspace_logged = None
        w.busy_since = None
        w.busy_tail = ""
        w.free_ram_mib = 2000
        w.low_ram = False
        w.ram_wait_logged = False
        w.chat_sends = 5
        w.goal_sends = 5
        w.goal_sent = True
        w.goal_acknowledged = False
        w.guard = mock.Mock()
        w.guard.user_busy.return_value = False
        w.ui = mock.Mock()
        w.ui.snapshot.return_value = object()
        w.ui.webview_root.return_value = object()
        w.log = lambda *a, **k: None
        w.emit = lambda *a, **k: None
        w._release_slot = lambda *a, **k: None
        w._workspace_ok = lambda *a, **k: True
        w._host_kind = lambda *a, **k: "cline"
        w._note_activity = lambda *a, **k: None

        st = mod.WebviewState()
        st.prompt = object()
        st.busy = False
        handover_calls = []
        w._handover = lambda s: handover_calls.append(s.context_phrase)

        with mock.patch.object(mod, "is_window_cloaked", return_value=False), \
             mock.patch.object(mod.user32, "IsWindow", return_value=True), \
             mock.patch.object(mod.user32, "IsWindowVisible", return_value=True), \
             mock.patch.object(mod.user32, "IsIconic", return_value=False), \
             mock.patch.object(mod, "read_state", return_value=st), \
             mock.patch.object(mod, "last_assistant_text", return_value="ok"), \
             mock.patch.object(mod, "refine_state", side_effect=lambda s, *a: s), \
             mock.patch.object(mod, "apply_current_errors", side_effect=lambda _d, s: s), \
             mock.patch.object(mod, "decide_action", return_value=("observe", None)):
            w._scan()
        self.assertEqual(len(handover_calls), 1)
        self.assertIn("5/5", handover_calls[0])

        # Scoped launcher & closer: never kills personal Chrome, Antigravity, or Earlier
        spawned = []
        mod.launch_cline_app(r"D:\Jobscraper-next", spawner=lambda kind, a, b: spawned.append((kind, a, b)))
        mod.launch_chatgpt_or_dots_app(spawner=lambda kind, a, b: spawned.append((kind, a, b)))
        self.assertEqual([s[0] for s in spawned], ["cline", "chatgpt"])

        killed = []
        fake_procs = [
            {"ProcessId": 101, "Name": "chrome.exe", "CommandLine": r'chrome.exe --user-data-dir="D:\computerusemcp\manual-cu-profile"'},
            {"ProcessId": 102, "Name": "chrome.exe", "CommandLine": r'chrome.exe --user-data-dir="C:\Users\sm\AppData\Local\Google\Chrome\User Data"'},
            {"ProcessId": 103, "Name": "cline-cli.exe", "CommandLine": r'cline-cli --cwd D:/Jobscraper-next'},
            {"ProcessId": 104, "Name": "cline-cli.exe", "CommandLine": r'cline-cli --cwd D:/Earlier'},
            {"ProcessId": 105, "Name": "Antigravity.exe", "CommandLine": r'Antigravity.exe'},
            {"ProcessId": 106, "Name": "powershell.exe", "CommandLine": r'powershell -File scripts\overnight-keepalive.ps1'},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "out"), exist_ok=True)
            res = mod.close_automation_apps(
                tmp,
                process_lister=lambda: fake_procs,
                pid_killer=lambda pid: killed.append(pid) or True,
            )
            self.assertTrue(res["stop_flag_written"])
            self.assertTrue(os.path.exists(os.path.join(tmp, "out", "overnight-keepalive.stop")))
            self.assertEqual(killed, [101, 106])
            self.assertNotIn(102, killed)
            self.assertNotIn(104, killed)
            self.assertNotIn(105, killed)

        # Also check workspace-scoped cline-cli match with workspace_dir=D:\Jobscraper-next without touching live disk:
        fake_procs2 = [
            {"ProcessId": 203, "Name": "cline-cli.exe", "CommandLine": r'cline-cli --cwd D:/Jobscraper-next'},
            {"ProcessId": 204, "Name": "cline-cli.exe", "CommandLine": r'cline-cli --cwd D:/Earlier'},
        ]
        killed2 = []
        with mock.patch("os.path.isdir", return_value=False):
            mod.close_automation_apps(
                r"D:\Jobscraper-next",
                process_lister=lambda: fake_procs2,
                pid_killer=lambda pid: killed2.append(pid) or True,
            )
        self.assertEqual(killed2, [203])


if __name__ == "__main__":
    unittest.main()
