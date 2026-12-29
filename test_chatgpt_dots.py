# -*- coding: utf-8 -*-
"""Unit tests for ChatGPT Desktop, Codex, and OpenAI Dots unlimited auto-resume support."""

import datetime as dt
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cline_auto_continue as mod


def make_node(name="", kind="GroupControl", parent=None, rect=(0, 0, 1000, 800), role=""):
    n = mod.Node(name, kind, rect, role=role)
    if parent is not None:
        n.parent = parent
        parent.children.append(n)
    return n


class TestChatGPTAndDots(unittest.TestCase):
    def test_host_window_label_and_classification(self):
        big = (0, 0, 1280, 800)
        tiny = (0, 0, 50, 40)
        self.assertEqual(
            mod.host_window_label("chatgpt.exe", "Chrome_WidgetWin_1", "ChatGPT", big),
            "ChatGPT / Dots — ChatGPT",
        )
        self.assertEqual(
            mod.host_window_label("codex.exe", "Chrome_WidgetWin_1", "Codex", big),
            "ChatGPT / Codex — Codex",
        )
        self.assertIsNone(mod.host_window_label("chatgpt.exe", "Chrome_WidgetWin_1", "ChatGPT", tiny))
        self.assertIsNone(mod.host_window_label("chatgpt.exe", "tooltips_class32", "tip", big))

        # Browser tabs: match ChatGPT and OpenAI Dots, reject unrelated or job-application tabs.
        self.assertEqual(
            mod.host_window_label("chrome.exe", "Chrome_WidgetWin_1", "ChatGPT - Google Chrome", big),
            "ChatGPT / Dots (Web) — ChatGPT",
        )
        self.assertEqual(
            mod.host_window_label("msedge.exe", "Chrome_WidgetWin_1", "Dots — Daily Inbox - Personal - Microsoft Edge", big),
            "ChatGPT / Dots (Web) — Dots — Daily Inbox",
        )
        self.assertEqual(
            mod.host_window_label("chrome.exe", "Chrome_WidgetWin_1", "Research notes - ChatGPT - Google Chrome", big),
            "ChatGPT / Dots (Web) — Research notes - ChatGPT",
        )
        self.assertIsNone(
            mod.host_window_label("chrome.exe", "Chrome_WidgetWin_1", "Job Application for Geospatial Developer at Ardent - Google Chrome", big)
        )
        self.assertIsNone(
            mod.host_window_label("chrome.exe", "Chrome_WidgetWin_1", "Connecting the dots puzzle - Google Chrome", big)
        )
        self.assertIsNone(
            mod.host_window_label("chrome.exe", "Chrome_WidgetWin_1", "Job Application - Senior ChatGPT Engineer - Google Chrome", big)
        )
        self.assertIsNone(mod.host_window_label("chrome.exe", "Chrome_WidgetWin_1", "ChatGPT - Google Chrome", big, include_browser_chatgpt=False))

        # Dots view transcript fallback (Job2 speaker header left of composer, profile badge ignored)
        dots_doc = make_node("Job2", "DocumentControl", rect=(0, 0, 1920, 1079))
        dots_prompt = make_node("Message", "EditControl", dots_doc, rect=(714, 1009, 1487, 1054), role="textbox")
        make_node("You", "TextControl", dots_doc, rect=(1581, 490, 1611, 514))
        make_node("Dont wait for ci and do 6.2 astra ultra", "TextControl", dots_doc, rect=(825, 500, 1113, 524))
        make_node("Job2", "TextControl", dots_doc, rect=(663, 747, 700, 771))
        make_node("Penguin, Crab, and Bat passed 21 GIF checks.", "TextControl", dots_doc, rect=(683, 832, 1448, 906))
        make_node("What should NTsy do?", "TextControl", dots_doc, rect=(683, 925, 1411, 974))
        prof_btn = make_node("Open Job2's profile", "ButtonControl", dots_doc, rect=(1083, 110, 1163, 213))
        make_node("Job2", "TextControl", prof_btn, rect=(1096, 181, 1140, 209))
        tail = mod.last_assistant_text(dots_doc, dots_prompt, host_kind="chatgpt")
        self.assertIn("Penguin, Crab, and Bat passed 21 GIF checks.", tail)
        self.assertIn("What should NTsy do?", tail)
        self.assertNotIn("Dont wait for ci", tail)
        # If user sent the newest message and Dot hasn't replied yet, return empty.
        make_node("You", "TextControl", dots_doc, rect=(1581, 980, 1611, 999))
        self.assertEqual(mod.last_assistant_text(dots_doc, dots_prompt, host_kind="chatgpt"), "")

        # Off-bottom scrolled messages (y > prompt.rect[1]) still captured; placeholder ignored as draft.
        make_node("Job2", "TextControl", dots_doc, rect=(663, 1400, 700, 1424))
        make_node("Latest scrolled reply below viewport.", "TextControl", dots_doc, rect=(683, 1430, 1200, 1460))
        make_node("Send a message", "TextControl", dots_doc, rect=(714, 1020, 839, 1043))
        scrolled_tail = mod.last_assistant_text(dots_doc, dots_prompt, host_kind="chatgpt")
        self.assertEqual(scrolled_tail, "Latest scrolled reply below viewport.")
        self.assertTrue(mod.is_composer_empty("Send a message", host_kind="chatgpt"))
        self.assertTrue(mod.is_composer_empty("Send a message\n", host_kind="chatgpt"))
        self.assertFalse(mod.is_composer_empty("Send a message", host_kind="cline"))
        self.assertFalse(mod.is_composer_empty("my draft", host_kind="chatgpt"))

        # Classification helpers
        self.assertEqual(mod.host_kind_for_exe("chatgpt.exe", "ChatGPT"), "chatgpt")
        self.assertEqual(mod.host_kind_for_exe("codex.exe", "Codex"), "chatgpt")
        self.assertEqual(mod.host_kind_for_exe("chrome.exe", "ChatGPT - Google Chrome"), "chatgpt")
        self.assertEqual(mod.host_kind_for_exe("chrome.exe", "Random tab - Google Chrome"), "cline")
        self.assertEqual(mod.host_kind_for_exe("cline-app.exe", "Cline v0.0.52"), "cline")
        self.assertEqual(mod.host_kind_from_label("ChatGPT / Dots (Web) — ChatGPT"), "chatgpt")
        self.assertEqual(mod.host_kind_from_label("Cline Desktop — Cline v0.0.52"), "cline")

    def test_chatgpt_prompt_stop_continue_retry_and_approval_detection(self):
        doc = make_node("ChatGPT", "DocumentControl", rect=(0, 0, 1200, 800))
        box = make_node("Ask anything", "EditControl", doc, rect=(250, 700, 1050, 760))
        make_node("Stop generating", "ButtonControl", doc, rect=(1060, 710, 1120, 750))
        st = mod.read_state(doc, host_kind="chatgpt")
        self.assertIs(st.prompt, box)
        self.assertTrue(st.busy)

        doc2 = make_node("ChatGPT", "DocumentControl", rect=(0, 0, 1200, 800))
        make_node("Ask your dot anything", "EditControl", doc2, rect=(250, 700, 1050, 760))
        cont = make_node("Continue generating", "ButtonControl", doc2, rect=(500, 620, 660, 655))
        st2 = mod.read_state(doc2, host_kind="chatgpt")
        self.assertFalse(st2.busy)
        self.assertIs(st2.resume, cont)
        self.assertEqual(mod.decide_action(st2, {"auto_resume": True})[0], "resume")

        doc3 = make_node("ChatGPT", "DocumentControl", rect=(0, 0, 1200, 800))
        make_node("Message ChatGPT", "EditControl", doc3, rect=(250, 700, 1050, 760))
        regen = make_node("Regenerate response", "ButtonControl", doc3, rect=(500, 620, 660, 655))
        st3 = mod.read_state(doc3, host_kind="chatgpt")
        self.assertIs(st3.retry, regen)
        self.assertEqual(mod.decide_action(st3, {"auto_retry": True})[0], "retry")

        doc4 = make_node("ChatGPT", "DocumentControl", rect=(0, 0, 1200, 800))
        make_node("Ask anything", "EditControl", doc4, rect=(250, 700, 1050, 760))
        allow = make_node("Allow once", "ButtonControl", doc4, rect=(500, 620, 600, 655))
        make_node("Deny", "ButtonControl", doc4, rect=(610, 620, 690, 655))
        st4 = mod.read_state(doc4, host_kind="chatgpt")
        self.assertIs(st4.approve, allow)

        doc5 = make_node("ChatGPT", "DocumentControl", rect=(0, 0, 1200, 800))
        make_node("Ask anything", "EditControl", doc5, rect=(250, 700, 1050, 760))
        new_btn = make_node("New chat", "ButtonControl", doc5, rect=(260, 20, 360, 56))
        self.assertIs(mod.find_new_session_button(doc5, host_kind="chatgpt"), new_btn)

        # OpenAI Dots typing indicator above composer marks busy even without a Stop button.
        doc6 = make_node("Job2", "DocumentControl", rect=(0, 0, 1920, 1079))
        make_node("Message", "EditControl", doc6, rect=(714, 1009, 1487, 1054))
        make_node("Job2 is typing…", "TextControl", doc6, rect=(683, 939, 820, 965))
        make_node("Send", "ButtonControl", doc6, rect=(1538, 1014, 1573, 1049))
        st6 = mod.read_state(doc6, host_kind="chatgpt")
        self.assertTrue(st6.busy)
        self.assertEqual(mod.decide_action(st6, {"auto_continue": True})[0], "observe")

    def test_unlimited_goal_decision_and_webview_fallback(self):
        self.assertEqual(mod.goal_decision("Ship all", False, 5000, 30, unlimited=True), "continue")
        self.assertEqual(mod.goal_decision("Ship all", True, 5000, 30, unlimited=True), "stop_done")
        self.assertEqual(mod.goal_decision("Ship all", False, 30, 30, unlimited=False), "stop_cap")

        # Native/wrapper window with composer directly under root (no DocumentControl match)
        win = make_node("ChatGPT", "WindowControl", rect=(0, 0, 1200, 800))
        make_node("Ask anything", "EditControl", win, rect=(250, 700, 1050, 760))
        worker = mod.MonitorWorker.__new__(mod.MonitorWorker)
        worker.cfg = {"host_mode": "chatgpt", "chatgpt_unlimited": True}
        worker.hwnd = 99
        ui = mod.ClineUI(worker)
        self.assertIs(ui.webview_root(win, host_kind="chatgpt"), win)

    def test_chatgpt_mode_skips_cline_headless_slots_and_supervisor(self):
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.hwnd = 999
        w.cfg = {
            "host_mode": "chatgpt",
            "chatgpt_unlimited": True,
            "workspace_dir": r"D:\Jobscraper-next",
            "project_name": "Jobscraper-next",
            "headless_attach": True,
            "intelligent_supervision": True,
            "freeinference_daily_reset": True,
            "max_unknown_limit_minutes": 1,
            "auto_retry": True,
            "auto_continue": True,
            "dry_run": False,
        }
        w.log = lambda msg, level="info": w._logs.append((level, msg))
        w._logs = []
        w.emit = lambda ev, data=None: None
        w._stop_event = threading.Event()
        w.limit_seen_at = dt.datetime.now() - dt.timedelta(minutes=2)
        w.reset_at = None
        w.limit_phrase = "daily cost quota exceeded"
        w.limit_reset = None
        w.retry_count = 0
        w.retry_wait_until = 0.0
        sent = []
        stopped = []
        w._send_resume_message = lambda: sent.append(True)
        w._stop_watching = lambda: stopped.append(True)

        self.assertFalse(w._headless_ready())
        self.assertTrue(w._workspace_ok(mod.WebviewState(workspace="Other")))
        self.assertEqual(w._collect_supervisor_guidance("harvest_123_abc"), ("", False))
        # No FreeInference midnight-UTC reset, no stop watching on ambiguous limit notice
        st = mod.WebviewState(prompt=make_node("Ask anything", "EditControl"), limit_phrase="daily cost quota exceeded")
        w._handle_limit(st)
        self.assertEqual(stopped, [])
        self.assertEqual(sent, [True])
        self.assertIsNone(w.reset_at)

    def test_cli_args_mode_and_unlimited(self):
        parsed = mod._parse_cli_args(["--config", "chatgpt_dots_config.json", "--mode", "chatgpt", "--unlimited"])
        self.assertEqual(parsed["config"], "chatgpt_dots_config.json")
        self.assertEqual(parsed["mode"], "chatgpt")
        self.assertTrue(parsed["unlimited"])
        self.assertTrue(mod.chatgpt_dots_options()["chatgpt_unlimited"])
        self.assertTrue(mod.chatgpt_dots_options()["unlimited_mode"])
        self.assertTrue(mod.chatgpt_dots_options()["auto_approve"])
        self.assertEqual(mod.chatgpt_dots_options()["idle_quiet_s"], 1200)
        self.assertEqual(mod.chatgpt_dots_options()["scan_interval_s"], 30)
        self.assertEqual(mod.chatgpt_dots_options()["chatgpt_dots_max_lanes"], 1)
        self.assertFalse(mod.chatgpt_dots_options()["freeinference_daily_reset"])
        self.assertFalse(mod.chatgpt_dots_options()["headless_attach"])

    def test_uia_transient_child_tolerance_and_restore_label(self):
        class _Rect:
            left, top, right, bottom = 0, 0, 800, 600
        class _GoodCtrl:
            def __init__(self, name, ctype):
                self.Name, self.ControlTypeName, self.AriaRole = name, ctype, ""
                self.BoundingRectangle = _Rect()
        class _FlakyChild:
            @property
            def BoundingRectangle(self):
                raise OSError("transient vanish")
        fake_nodes = [
            (_GoodCtrl("Job2", "DocumentControl"), 0),
            (_FlakyChild(), 1),
            (_GoodCtrl("Message", "EditControl"), 1),
        ]
        fake_auto = mock.MagicMock()
        fake_auto.WalkControl.return_value = fake_nodes
        with mock.patch.dict(sys.modules, {"uiautomation": fake_auto}):
            tree = mod.read_uia_tree(object())
        self.assertTrue(any(n.type == "DocumentControl" for n in tree.walk()))
        self.assertTrue(any(n.name == "Message" for n in tree.walk()))
        fake_auto.WalkControl.return_value = [(_FlakyChild(), 0)]
        with mock.patch.dict(sys.modules, {"uiautomation": fake_auto}):
            with self.assertRaises(RuntimeError):
                mod.read_uia_tree(object())

    def test_idle_countdown_status_and_log(self):
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = {"idle_quiet_s": 90}
        w.idle_since = None
        w.focus_retry_at = 0.0
        w._logs = []
        w.log = lambda msg, level="info": w._logs.append((level, msg))
        statuses = []
        w.emit = lambda ev, data=None: statuses.append((ev, data)) if ev == "status" else None
        sent = []
        w._send_message = lambda: sent.append(True)
        st = mod.WebviewState(prompt=make_node("Message", "EditControl"))
        w._handle_send(st)
        self.assertEqual(sent, [])
        self.assertTrue(any("waiting 90 s" in m for _, m in w._logs))
        self.assertEqual(statuses[-1][1]["action"], "send")
        self.assertRegex(statuses[-1][1]["limit"], r"^in \d+s$")
        w.idle_since -= 95
        w._handle_send(st)
        self.assertEqual(sent, [True])

    def test_daily_dots_20h_limit_pauses_instead_of_spamming(self):
        notice = "I’ve reached the daily dots limit on your Plus plan. Ask me again in about 20 hours, or upgrade."
        base = dt.datetime(2026, 12, 24, 3, 10, 0)
        parsed = mod.parse_reset_time(notice, now=base)
        self.assertEqual(parsed, base + dt.timedelta(hours=20))
        st = mod.WebviewState(prompt=make_node("Message", "EditControl"))
        mod.refine_state(st, notice)
        self.assertIsNotNone(st.limit_phrase)
        self.assertIsNotNone(st.limit_reset)
        self.assertEqual(mod.decide_action(st, {"auto_continue": True})[0], "wait_limit")
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = {"host_mode": "chatgpt", "unlimited_mode": True, "auto_retry": True, "send_delay_after_reset_s": 30}
        w._logs = []
        w.log = lambda msg, level="info": w._logs.append((level, msg))
        w.limit_seen_at = None
        w.reset_at = None
        sent = []
        w._send_resume_message = lambda: sent.append(True)
        w._handle_limit(st)
        self.assertEqual(sent, [])
        self.assertIsNotNone(w.reset_at)
        self.assertTrue(any("pausing until" in m for _, m in w._logs))

    def test_chatgpt_slow_paste_readback_and_post_write_error_boundary(self):
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.hwnd = 2294004
        w.state = mod.MonitorWorker.MONITORING
        w.claim = object()
        w.cmds = __import__("queue").Queue()
        w.run_deadline = None
        w._stop_event = threading.Event()
        w._host_kind = lambda: "chatgpt"
        w._focus_window = lambda hwnd: None
        w.cfg = {"host_mode": "chatgpt", "dry_run": False}
        w.guard = mock.Mock()
        w.guard.user_busy.return_value = False
        ui = mod.ClineUI(w)

        class FakeCtrl:
            def __init__(self):
                self._rid = [42, 7]
            def GetRuntimeId(self):
                return self._rid
            def SetFocus(self):
                return None

        ctrl = FakeCtrl()
        prompt = mod.Node("Message", "EditControl", (100, 100, 500, 200), control=ctrl)
        payload = "Work toward this goal: ship Big-Goal\n\nhttps://github.com/smresponsibilities/Agent"
        # First pre-write check sees empty, then 10 slow ProseMirror ticks before reflecting payload.
        reads = iter(["Send a message", "Send a message", "Send a message"] + [""] * 10 + [payload] * 4)
        keys = []

        class _FakeUser32:
            def GetForegroundWindow(self):
                return 2294004

        with mock.patch.object(mod, "_FocusCoordinator", return_value=mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False)), \
             mock.patch.object(mod, "user32", _FakeUser32()), \
             mock.patch.object(ui, "_focused_editor", return_value=ctrl), \
             mock.patch.object(ui, "_value", side_effect=lambda n: next(reads, payload)), \
             mock.patch.object(mod, "set_clipboard_text", return_value=True), \
             mock.patch("uiautomation.SendKeys", side_effect=lambda k, **kw: keys.append(k)), \
             mock.patch.object(mod.time, "sleep", return_value=None):
            ui.send(prompt, payload)
        self.assertEqual(keys, ["{Ctrl}v", "{Enter}"])

        # Post-write readback mismatch must raise RuntimeError (uncertain), NOT BeforeWriteDeferred.
        bad_reads = iter(["Send a message", "Send a message", "Send a message"] + ["wrong text"] * 30)
        keys2 = []
        with mock.patch.object(mod, "_FocusCoordinator", return_value=mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False)), \
             mock.patch.object(mod, "user32", _FakeUser32()), \
             mock.patch.object(ui, "_focused_editor", return_value=ctrl), \
             mock.patch.object(ui, "_value", side_effect=lambda n: next(bad_reads, "wrong text")), \
             mock.patch.object(mod, "set_clipboard_text", return_value=True), \
             mock.patch("uiautomation.SendKeys", side_effect=lambda k, **kw: keys2.append(k)), \
             mock.patch.object(mod.time, "sleep", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                ui.send(prompt, payload)
            self.assertNotIsInstance(ctx.exception, mod.BeforeWriteDeferred)
        self.assertEqual(keys2, ["{Ctrl}v"])

    def test_host_mode_isolation_prevents_chatgpt_and_cline_cross_bleed(self):
        cline_win = (8127306, "Cline Desktop — Cline v0.0.52", (0, 0, 1000, 800))
        chatgpt_win = (2294004, "ChatGPT / Dots — ChatGPT", (0, 0, 1000, 800))
        wins = [cline_win, chatgpt_win]

        # filter_windows_for_mode must strictly isolate chatgpt vs cline hosts
        self.assertEqual(mod.filter_windows_for_mode(wins, "chatgpt"), [chatgpt_win])
        self.assertEqual(mod.filter_windows_for_mode([cline_win], "chatgpt"), [])
        self.assertEqual(mod.filter_windows_for_mode(wins, "cline"), [cline_win])
        self.assertEqual(mod.filter_windows_for_mode([chatgpt_win], "cline"), [])
        self.assertTrue(mod.host_mode_mismatch("chatgpt", "cline"))
        self.assertTrue(mod.host_mode_mismatch("cline", "chatgpt"))
        self.assertFalse(mod.host_mode_mismatch("chatgpt", "chatgpt"))
        self.assertFalse(mod.host_mode_mismatch("auto", "cline"))

        # _pick_window in chatgpt mode must return None instead of falling back to Cline Desktop!
        w_chat = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w_chat.cfg = {"host_mode": "chatgpt", "project_name": ""}
        w_chat.hwnd = None
        w_chat.ui = mock.MagicMock()
        with mock.patch.object(mod, "claimed", return_value=False):
            self.assertIsNone(w_chat._pick_window([cline_win]))
            self.assertEqual(w_chat._pick_window(wins), 2294004)

        # _pick_window for Jobscraper-next (auto or cline) must never fall back to ChatGPT window!
        w_job = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w_job.cfg = {"host_mode": "auto", "project_name": "Jobscraper-next"}
        w_job.hwnd = None
        w_job.ui = mock.MagicMock()
        with mock.patch.object(mod, "claimed", return_value=False):
            self.assertIsNone(w_job._pick_window([chatgpt_win]))
            self.assertEqual(w_job._pick_window(wins), 8127306)

        # _host_kind must inspect real window executable first even if cfg['host_mode'] == 'chatgpt'
        w_real = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w_real.cfg = {"host_mode": "chatgpt"}
        w_real.hwnd = 8127306
        with mock.patch.object(mod, "process_exe_name", return_value="cline-app.exe"), \
             mock.patch.object(w_real, "_window_title", return_value="Cline v0.0.52"):
            self.assertEqual(w_real._host_kind(), "cline")

        # _scan must refuse and stop if a mismatched hwnd is ever attached
        w_scan = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w_scan.cfg = {"host_mode": "chatgpt"}
        w_scan.hwnd = 8127306
        w_scan._headless_thread = None
        w_scan._logs = []
        w_scan.log = lambda msg, level="info": w_scan._logs.append((level, msg))
        stopped = []
        w_scan._stop_watching = lambda: stopped.append(True)
        with mock.patch.object(w_scan, "_host_kind", return_value="cline"):
            w_scan._scan()
        self.assertEqual(stopped, [True])
        self.assertTrue(any("Refusing mismatched host window" in m for _, m in w_scan._logs))

    def test_dots_stop_on_limit_stops_worker_and_clears_night_expected_active(self):
        import json
        self.assertTrue(mod.LIMIT_PHRASES.search("You have reached your monthly dots usage limit."))
        self.assertTrue(mod.LIMIT_PHRASES.search("Out of dots for this period"))

        base = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(base, "chatgpt_dots_config.json"), "r", encoding="utf-8") as f:
            dcfg = json.load(f)
        self.assertTrue(dcfg.get("stop_on_limit"))

        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = dict(mod.DEFAULT_CONFIG)
        w.cfg.update({"host_mode": "chatgpt", "chatgpt_unlimited": True, "unlimited_mode": True, "stop_on_limit": True})
        w.limit_seen_at = None
        w.reset_at = None
        w.limit_phrase = None
        w.limit_reset = None
        w._logs = []
        w._emits = []
        w.log = lambda msg, level="info": w._logs.append((level, msg))
        w.emit = lambda kind, data=None: w._emits.append((kind, data))
        stopped = []
        def _fake_stop():
            stopped.append(True)
            w.emit("status", {"action": "stopped", "busy": False, "limit": None, "reset": None})
        w._stop_watching = _fake_stop

        st = mod.WebviewState()
        st.limit_phrase = "Monthly dots limit reached"
        w._handle_limit(st)
        self.assertEqual(stopped, [True])
        self.assertTrue(w.goal_acknowledged)
        actions = [d.get("action") for k, d in w._emits if k == "status"]
        self.assertEqual(actions[0], "limit_stopped")

        # Verify DotsPanel.poll sets expected_active = False on limit_stopped so Night Repair never restarts it
        import queue as _q
        import dots_and_night as dn
        lane = mock.Mock()
        lane.expected_active = True
        lane.user_stopped = False
        lane.last_action = None
        lane.repair_scheduled_at = 0.0
        lane.worker = mock.Mock()
        lane.worker.IDLE = "IDLE"
        lane.worker.state = "IDLE"
        lane.worker.out = _q.Queue()
        lane.worker.out.put(("status", {"action": "limit_stopped", "limit": "Monthly dots limit reached"}))
        lane.worker.out.put(("status", {"action": "stopped"}))

        panel = dn.DotsPanel.__new__(dn.DotsPanel)
        status_var = mock.Mock()
        panel.lane_widgets = [{"lane": lane, "status_var": status_var}]
        panel.app = mock.Mock()
        panel.poll(night_mode=True)
        self.assertFalse(lane.expected_active)
        self.assertEqual(lane.last_action, "limit_stopped")

    def test_chatgpt_send_button_fallback_and_unsubmitted_retry(self):
        import queue as _q
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = dict(mod.DEFAULT_CONFIG)
        w.cfg.update({"host_mode": "chatgpt", "chatgpt_unlimited": True, "dry_run": False, "network_probe_on_send": False, "max_focus_deferrals": 3})
        w.hwnd = 2294004
        w.claim = object()
        w.cmds = _q.Queue()
        w._stop_event = mock.MagicMock()
        w._stop_event.is_set.return_value = False
        w.state = w.MONITORING
        w.free_ram_mib = 2000
        w.low_ram = False
        w.ram_wait_logged = False
        w.focus_deferrals = 0
        w.focus_retry_at = 0.0
        w.goal_sends = 0
        w.chat_sends = 0
        w.goal_sent = False
        w.pending_send = False
        w.pending_since = None
        w.pending_tail = ""
        w.goal_acknowledged = False
        w.idle_since = time.monotonic() - 1250
        w.retry_count = 0
        w.network_retry_count = 0
        w._last_cleanup_at = time.monotonic()
        w.log = lambda *a, **k: None
        w._emits = []
        w.emit = lambda k, d=None: w._emits.append((k, d))
        w._host_kind = lambda hwnd=None: "chatgpt"
        w._workspace_ok = lambda st: True
        w._collect_supervisor_guidance = lambda tail: ("", False)

        # Case 1: Enter didn't clear composer -> Send button click submits and clears composer.
        prompt_node = mod.Node("Message", "EditControl", (714, 1009, 1487, 1054), control=object())
        send_node = mod.Node("Send", "ButtonControl", (1538, 1014, 1573, 1049), control=object())
        fake_state = mod.WebviewState(prompt=prompt_node, send=send_node)
        val_seq = iter(["stuck draft"] * 6 + ["Send a message"])
        w.ui = mock.Mock()
        w.ui.snapshot.return_value = object()
        w.ui.webview_root.return_value = object()
        w.ui._value.side_effect = lambda n: next(val_seq, "Send a message")
        with mock.patch.object(mod, "read_state", return_value=fake_state), \
             mock.patch.object(mod, "last_assistant_text", return_value="tail"), \
             mock.patch.object(mod.time, "sleep", return_value=None):
            ok = w._send_message()
        self.assertTrue(ok)
        w.ui.click.assert_called_once_with(send_node, lock_focus=True)
        self.assertEqual(w.goal_sends, 1)

        # Case 2: Both Enter & Send click leave draft unsent -> no false Message sent, retries cleanly.
        w.pending_send = False
        w.pending_since = None
        w.goal_sends = 0
        w.focus_retry_at = 0.0
        w.ui = mock.Mock()
        w.ui.snapshot.return_value = object()
        w.ui.webview_root.return_value = object()
        w.ui._value.return_value = "still unsent draft"
        with mock.patch.object(mod, "read_state", return_value=fake_state), \
             mock.patch.object(mod, "last_assistant_text", return_value="tail"), \
             mock.patch.object(mod.time, "sleep", return_value=None):
            ok2 = w._send_message()
        self.assertFalse(ok2)
        self.assertEqual(w.goal_sends, 0)
        self.assertFalse(w.pending_send)
        self.assertGreater(w.focus_retry_at, time.monotonic())

        # Case 3: Hitting focus deferral cap on unlimited ChatGPT backs off 60s instead of stopping.
        w.focus_deferrals = 2
        w.focus_retry_at = 0.0
        stopped = []
        w._stop_watching = lambda: stopped.append(True)
        w.ui.send.side_effect = mod.BeforeWriteDeferred("Composer focus not verified")
        with mock.patch.object(mod, "read_state", return_value=fake_state), \
             mock.patch.object(mod, "last_assistant_text", return_value="tail"):
            ok3 = w._send_message()
        self.assertFalse(ok3)
        self.assertEqual(stopped, [])
        self.assertEqual(w.focus_deferrals, 0)
        self.assertGreater(w.focus_retry_at, time.monotonic() + 30)

    def test_host_lost_triggers_dots_relaunch_and_reattach(self):
        import queue as _q
        import dots_and_night as dn
        lane = mock.Mock()
        lane.expected_active = True
        lane.user_stopped = False
        lane.selected_hwnd = 999999
        lane.last_action = None
        lane.repair_scheduled_at = 0.0
        lane._launch_attempted_at = 0.0
        lane.worker = mock.Mock()
        lane.worker.IDLE = "IDLE"
        lane.worker.state = "IDLE"
        lane.worker.out = _q.Queue()
        lane.worker.out.put(("status", {"action": "host_lost", "limit": "Host window closed"}))
        lane.worker.out.put(("status", {"action": "stopped"}))

        panel = dn.DotsPanel.__new__(dn.DotsPanel)
        panel.mod = mod
        panel.chat_windows = []
        panel.lane_widgets = [{"lane": lane, "status_var": mock.Mock()}]
        panel.app = mock.Mock()

        # Pass 1: schedules repair in 8s and preserves last_action == "host_lost"
        panel.poll(night_mode=True)
        self.assertEqual(lane.last_action, "host_lost")
        self.assertGreater(lane.repair_scheduled_at, 0.0)

        # Pass 2: no live ChatGPT window -> relaunches ChatGPT app
        lane.repair_scheduled_at = time.monotonic() - 1.0
        with mock.patch.object(panel, "refresh_windows", side_effect=lambda: setattr(panel, "chat_windows", [])), \
             mock.patch.object(mod, "launch_chatgpt_or_dots_app", return_value=(True, "ok")) as launch_mock:
            panel.poll(night_mode=True)
        launch_mock.assert_called_once()
        self.assertGreater(lane.repair_scheduled_at, time.monotonic())

        # Pass 3: live ChatGPT window appears -> reattaches and calls start_watching
        lane.repair_scheduled_at = time.monotonic() - 1.0
        new_wins = [(888001, "ChatGPT / Dots — ChatGPT", (0, 0, 1200, 800))]
        with mock.patch.object(panel, "refresh_windows", side_effect=lambda: setattr(panel, "chat_windows", new_wins)), \
             mock.patch.object(mod, "claimed", return_value=False):
            panel.poll(night_mode=True)
        self.assertEqual(lane.selected_hwnd, 888001)
        lane.start_watching.assert_called_once_with(888001)

    def test_manual_send_retries_after_focus_deferral_without_1200s_reset(self):
        import queue as _q
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = dict(mod.DEFAULT_CONFIG)
        w.cfg.update({"host_mode": "chatgpt", "chatgpt_unlimited": True, "idle_quiet_s": 1200, "dry_run": False, "network_probe_on_send": False})
        w.hwnd = 2294004
        w.claim = object()
        w.cmds = _q.Queue()
        w._stop_event = mock.MagicMock()
        w._stop_event.is_set.return_value = False
        w.state = w.MONITORING
        w.guard = mod.InputGuard(10)
        w.free_ram_mib = 2000
        w.low_ram = False
        w.ram_wait_logged = False
        w.focus_deferrals = 0
        w.focus_retry_at = 0.0
        w.manual_send_pending = False
        w.next_scan = 0.0
        w.goal_sends = 0
        w.chat_sends = 0
        w.goal_sent = False
        w.pending_send = False
        w.pending_since = None
        w.pending_tail = ""
        w.goal_acknowledged = False
        w.idle_since = time.monotonic() - 10  # only 10s elapsed of 1200s wait
        w.retry_count = 0
        w.network_retry_count = 0
        w._last_cleanup_at = time.monotonic()
        w.log = lambda *a, **k: None
        w._emits = []
        w.emit = lambda k, d=None: w._emits.append((k, d))
        w._host_kind = lambda hwnd=None: "chatgpt"
        w._workspace_ok = lambda st: True
        w._collect_supervisor_guidance = lambda tail: ("", False)

        prompt_node = mod.Node("Message", "EditControl", (714, 1009, 1487, 1054), control=object())
        fake_state = mod.WebviewState(prompt=prompt_node)
        w.ui = mock.Mock()
        w.ui.snapshot.return_value = object()
        w.ui.webview_root.return_value = object()
        w.ui._value.return_value = "Send a message"
        w.ui.send.side_effect = [mod.BeforeWriteDeferred("Composer focus not verified"), True]

        with mock.patch.object(mod, "read_state", return_value=fake_state), \
             mock.patch.object(mod, "last_assistant_text", return_value="tail"):
            w._send_now()
            self.assertTrue(w.manual_send_pending)
            self.assertGreater(w.guard.sending_until, time.monotonic())
            self.assertEqual(w.goal_sends, 0)

            # Before focus_retry_at expires, _handle_send must emit focus_retry, NOT "in 1186s"
            w._handle_send(fake_state)
            last_act = [d for k, d in w._emits if k == "status"][-1]
            self.assertEqual(last_act["action"], "focus_retry")
            self.assertIn("retrying in", last_act["limit"])

            # Once focus_retry_at elapses, _handle_send retries even though idle_since is only 10s (<1200s)
            w.focus_retry_at = time.monotonic() - 1.0
            w._handle_send(fake_state)
            self.assertEqual(w.goal_sends, 1)
            self.assertFalse(w.manual_send_pending)

    def test_chatgpt_long_prompt_chunks_clipboard_paste_to_avoid_file_attachment(self):
        w = mock.Mock()
        w.cfg = {"host_mode": "chatgpt", "dry_run": False}
        w.guard = mock.Mock()
        w.guard.user_busy.return_value = False
        w.claim = object()
        w.MONITORING = mod.MonitorWorker.MONITORING
        w.state = mod.MonitorWorker.MONITORING
        w._stop_event = mock.Mock()
        w._stop_event.is_set.return_value = False
        w.cmds = mock.Mock()
        w.cmds.empty.return_value = True
        w.run_deadline = None
        w.hwnd = 2294004
        w._host_kind.return_value = "chatgpt"
        w._focus_window = lambda hwnd: None
        ui = mod.ClineUI(w)

        class FakeCtrl:
            def __init__(self):
                self._rid = [99, 1]
            def GetRuntimeId(self):
                return self._rid
            def SetFocus(self):
                return None

        ctrl = FakeCtrl()
        prompt = mod.Node("Message", "EditControl", (100, 100, 500, 200), control=ctrl)
        long_payload = ("Line of instructions for Wave.\n" * 60).strip()  # ~1800 chars > 900
        pasted_chunks = []
        keys = []

        class _FakeUser32:
            def GetForegroundWindow(self):
                return 2294004

        reads = iter(["Send a message", "Send a message", "Send a message", long_payload, long_payload])
        with mock.patch.object(mod, "_FocusCoordinator", return_value=mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False)), \
             mock.patch.object(mod, "user32", _FakeUser32()), \
             mock.patch.object(ui, "_focused_editor", return_value=ctrl), \
             mock.patch.object(ui, "_value", side_effect=lambda n: next(reads, long_payload)), \
             mock.patch.object(mod, "set_clipboard_text", side_effect=lambda t: (pasted_chunks.append(t), True)[1]), \
             mock.patch("uiautomation.SendKeys", side_effect=lambda k, **kw: keys.append(k)), \
             mock.patch.object(mod.time, "sleep", return_value=None):
            ui.send(prompt, long_payload)

        self.assertGreaterEqual(len(pasted_chunks), 2)
        self.assertTrue(all(len(c) <= 850 for c in pasted_chunks))
        self.assertEqual("".join(pasted_chunks), long_payload)
        self.assertEqual(keys[-1], "{Enter}")
        self.assertEqual(keys.count("{Ctrl}v"), len(pasted_chunks))

    def test_headless_ignores_premature_goal_marker_when_goal_status_unmet(self):
        import io
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            scripts_dir = os.path.join(td, "scripts")
            os.makedirs(scripts_dir, exist_ok=True)
            with open(os.path.join(scripts_dir, "goal-status.mjs"), "w", encoding="utf-8") as f:
                f.write("// dummy\n")
            w = mod.MonitorWorker.__new__(mod.MonitorWorker)
            w.cfg = dict(mod.DEFAULT_CONFIG)
            w.cfg.update({"host_mode": "cline", "workspace_dir": td, "goal": "Reach 10000", "goal_done_marker": "GOAL REACHED"})
            w._stop_event = mock.Mock()
            w._stop_event.is_set.return_value = False
            w._headless_lock = __import__("threading").Lock()
            w._headless_proc = None
            w.hwnd = None
            w.goal_sends = 1
            w.chat_sends = 1
            w.goal_acknowledged = False
            w.retry_count = 0
            w.network_retry_count = 0
            w.concurrent_retry_count = 0
            w.idle_since = None
            w._last_headless_tail = ""
            w.log = mock.Mock()
            w.emit = lambda *a, **k: None
            w._release_slot = lambda *a, **k: None
            w._collect_supervisor_guidance = lambda tail="": ("[SUPERVISOR] GOAL applied=1548 target=10000", False)
            stopped = []
            w._stop_watching = lambda: stopped.append(True)

            fake_proc = mock.Mock()
            fake_proc.pid = 99999
            fake_proc.poll.return_value = 0
            fake_proc.wait.return_value = 0
            fake_proc.stdout = io.StringIO('{"type":"text","text":"Quoted marker:\\nGOAL REACHED"}\n')
            fake_proc.stderr = io.StringIO("")
        with mock.patch("subprocess.Popen", return_value=fake_proc):
            w._run_headless_process("cline-cli.exe", td, "prompt", "no_host_window")
        self.assertEqual(stopped, [])
        self.assertFalse(w.goal_acknowledged)

    def test_is_composer_empty_handles_dot_and_codex_placeholders(self):
        self.assertTrue(mod.is_composer_empty("Ask your Dot anything", host_kind="chatgpt"))
        self.assertTrue(mod.is_composer_empty("Work with Codex...", host_kind="chatgpt"))
        self.assertTrue(mod.is_composer_empty("   \n  ", host_kind="chatgpt"))
        self.assertFalse(mod.is_composer_empty("Execute wave 46", host_kind="chatgpt"))

    def test_send_message_accepts_busy_fresh_state_without_double_send(self):
        import queue as _q
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = dict(mod.DEFAULT_CONFIG)
        w.cfg.update({"host_mode": "chatgpt", "chatgpt_unlimited": True, "idle_quiet_s": 1200, "dry_run": False, "network_probe_on_send": False})
        w.hwnd = 2294004
        w.claim = object()
        w.cmds = _q.Queue()
        w._stop_event = mock.MagicMock()
        w._stop_event.is_set.return_value = False
        w.state = w.MONITORING
        w.guard = mod.InputGuard(10)
        w.free_ram_mib = 2000
        w.low_ram = False
        w.ram_wait_logged = False
        w.focus_deferrals = 0
        w.focus_retry_at = 0.0
        w.manual_send_pending = False
        w.next_scan = 0.0
        w.goal_sends = 0
        w.chat_sends = 0
        w.goal_sent = False
        w.pending_send = False
        w.pending_since = None
        w.pending_tail = ""
        w.goal_acknowledged = False
        w.idle_since = time.monotonic() - 1250
        w.retry_count = 0
        w.network_retry_count = 0
        w._last_cleanup_at = time.monotonic()
        w.log = lambda *a, **k: None
        w._emits = []
        w.emit = lambda k, d=None: w._emits.append((k, d))
        w._host_kind = lambda hwnd=None: "chatgpt"
        w._workspace_ok = lambda st: True
        w._collect_supervisor_guidance = lambda tail: ("", False)

        prompt_node = mod.Node("Message", "EditControl", (714, 1009, 1487, 1054), control=object())
        send_node = mod.Node("Send", "ButtonControl", (1538, 1014, 1573, 1049), control=object())
        idle_state = mod.WebviewState(prompt=prompt_node, send=send_node, busy=False)
        busy_state = mod.WebviewState(prompt=prompt_node, send=None, busy=True)
        states = iter([idle_state, busy_state])
        w.ui = mock.Mock()
        w.ui.snapshot.return_value = object()
        w.ui.webview_root.return_value = object()
        w.ui._value.return_value = "EXECUTE"
        with mock.patch.object(mod, "read_state", side_effect=lambda *a, **k: next(states, busy_state)), \
             mock.patch.object(mod, "last_assistant_text", return_value="tail"), \
             mock.patch.object(mod.time, "sleep", return_value=None):
            ok = w._send_message()
        self.assertTrue(ok)
        w.ui.click.assert_not_called()
        self.assertEqual(w.goal_sends, 1)

    def test_popup_steals_focus_before_enter_recovers_or_defers_without_send_uncertain(self):
        import queue as _q
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = dict(mod.DEFAULT_CONFIG)
        w.cfg.update({"host_mode": "chatgpt", "chatgpt_unlimited": True, "dry_run": False})
        w.hwnd = 2294004
        w.claim = object()
        w.cmds = _q.Queue()
        w._stop_event = mock.MagicMock()
        w._stop_event.is_set.return_value = False
        w.state = w.MONITORING
        w.run_deadline = None
        w.guard = mod.InputGuard(10)
        w.log = lambda *a, **k: None
        w._host_kind = lambda hwnd=None: "chatgpt"
        w._focus_window = mock.Mock()
        ui = mod.ClineUI(w)

        ctrl = mock.MagicMock()
        ctrl.GetRuntimeId.return_value = (1, 2, 3)
        prompt = mod.Node("Ask anything", "EditControl", (700, 900, 1400, 960), control=ctrl)

        # Case 1: Chrome popup stole focus after paste, then focus recovery restores it and presses Enter cleanly.
        focused_seq = iter([ctrl, ctrl, None, ctrl])
        keys = []
        with mock.patch.object(ui, "_focused_editor", side_effect=lambda p: next(focused_seq, ctrl)), \
             mock.patch.object(ui, "_value", return_value="Hello Dot"), \
             mock.patch("uiautomation.SendKeys", side_effect=lambda k, **kw: keys.append(k)), \
             mock.patch.object(mod.time, "sleep", return_value=None):
            ui._complete_send(prompt, "Hello Dot", reuse_self_draft=True)
        self.assertEqual(keys[-1], "{Enter}")
        w._focus_window.assert_called()

        # Case 2: Persistent popup keeps focus blocked -> raises BeforeWriteDeferred (clean retry, NOT RuntimeError/send_uncertain).
        focused_seq2 = iter([ctrl, ctrl, None, None, None])
        with mock.patch.object(ui, "_focused_editor", side_effect=lambda p: next(focused_seq2, None)), \
             mock.patch.object(ui, "_value", return_value="Hello Dot"), \
             mock.patch.object(mod.time, "sleep", return_value=None):
            with self.assertRaises(mod.BeforeWriteDeferred):
                ui._complete_send(prompt, "Hello Dot", reuse_self_draft=True)

    def test_popup_before_first_paste_defers_and_dots_hot_reload_tracks_user_prompt_edits(self):
        import json
        import queue as _q
        import tempfile
        import dots_and_night as dn

        # 1. Popup stealing focus before chunk 0 defers safely without pasting into Chrome.
        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = dict(mod.DEFAULT_CONFIG)
        w.cfg.update({"host_mode": "chatgpt", "chatgpt_unlimited": True, "dry_run": False})
        w.hwnd = 2294004
        w.claim = object()
        w.cmds = _q.Queue()
        w._stop_event = mock.MagicMock()
        w._stop_event.is_set.return_value = False
        w.state = w.MONITORING
        w.run_deadline = None
        w.guard = mod.InputGuard(10)
        w.log = lambda *a, **k: None
        w._host_kind = lambda hwnd=None: "chatgpt"
        w._focus_window = mock.Mock()
        ui = mod.ClineUI(w)
        ctrl = mock.MagicMock()
        ctrl.GetRuntimeId.return_value = (1, 2, 3)
        prompt = mod.Node("Ask anything", "EditControl", (700, 900, 1400, 960), control=ctrl)
        seq = iter([ctrl, ctrl, None, None])
        with mock.patch.object(ui, "_focused_editor", side_effect=lambda p: next(seq, None)), \
             mock.patch.object(ui, "_value", return_value="Ask anything"), \
             mock.patch.object(mod.time, "sleep", return_value=None):
            with self.assertRaises(mod.BeforeWriteDeferred):
                ui._complete_send(prompt, "New message", reuse_self_draft=False)

        # 2. DotsLane hot-reloads user changes to config file on disk cleanly.
        with tempfile.TemporaryDirectory() as td:
            cfg_p = os.path.join(td, "chatgpt_dots_config.json")
            with open(cfg_p, "w", encoding="utf-8") as f:
                json.dump({"host_mode": "chatgpt", "idle_quiet_s": 600, "goal": "G1", "message": "M1"}, f)
            lane = dn.DotsLane.__new__(dn.DotsLane)
            lane.slot_idx = 0
            lane.slot_id = 1
            lane.config_path = cfg_p
            lane.mod = mod
            lane._extra_meta = {}
            lane.cfg = dict(mod.DEFAULT_CONFIG)
            lane.cfg.update({"host_mode": "chatgpt", "idle_quiet_s": 600, "goal": "G1", "message": "M1"})
            lane.worker = mock.Mock()
            lane._last_file_mtime = lane._read_mtime() - 5.0
            with open(cfg_p, "w", encoding="utf-8") as f:
                json.dump({"host_mode": "chatgpt", "idle_quiet_s": 900, "goal": "G2", "message": "M2"}, f)
            changed = lane.reload_if_changed()
            self.assertTrue(changed)
            self.assertEqual(lane.cfg["idle_quiet_s"], 900)
            self.assertEqual(lane.cfg["goal"], "G2")
            self.assertEqual(lane.cfg["message"], "M2")
            lane.worker.command.assert_called_once()

    def test_mouse_busy_preserves_focus_cap_and_streaming_busy_skips_send_failed(self):
        import queue as _q

        w = mod.MonitorWorker.__new__(mod.MonitorWorker)
        w.cfg = dict(mod.DEFAULT_CONFIG)
        w.cfg.update({"host_mode": "chatgpt", "chatgpt_unlimited": True, "dry_run": False, "goal": ""})
        w.hwnd = 2294004
        w.claim = object()
        w.cmds = _q.Queue()
        w._stop_event = mock.MagicMock()
        w._stop_event.is_set.return_value = False
        w.state = w.MONITORING
        w.run_deadline = None
        w.guard = mock.MagicMock()
        w.guard.user_busy.side_effect = [False, True]
        logs = []
        statuses = []
        w.log = lambda msg, level="info": logs.append((level, msg))
        w.emit = lambda kind, payload: statuses.append((kind, payload))
        w._host_kind = lambda hwnd=None: "chatgpt"
        w._focus_window = mock.Mock()
        w._workspace_ok = lambda st: True
        w._ram_allows_action = lambda: True
        w._run_supervisor_maintenance = lambda **k: None
        w._collect_supervisor_guidance = lambda tail="": ("", False)

        # 1. Mouse move between user_busy() and click() raises UserBusyDeferred (does not burn focus_deferrals).
        ui = mod.ClineUI(w)
        ctrl = mock.MagicMock()
        prompt = mod.Node("Ask anything", "EditControl", (700, 900, 1400, 960), control=ctrl)
        with mock.patch.object(ui, "_value", return_value="Ask anything"), \
             mock.patch.object(ui, "_focused_editor", return_value=None), \
             mock.patch.object(ui, "click", side_effect=RuntimeError("Someone is using the mouse; action deferred")):
            with self.assertRaises(mod.UserBusyDeferred):
                ui.send(prompt, "Hello")

        # 2. _send_message when state.busy is True (actively streaming) returns False cleanly without "Send failed".
        w.guard.user_busy.side_effect = None
        w.guard.user_busy.return_value = False
        w.ui = mock.MagicMock()
        w.ui.snapshot.return_value = mod.Node("Root", "WindowControl", (0, 0, 1200, 900))
        w.ui.webview_root.return_value = mod.Node("ChatGPT", "DocumentControl", (0, 0, 1200, 900))
        busy_state = mod.WebviewState(prompt=prompt, busy=True)
        w.focus_retry_at = 0.0
        w.focus_deferrals = 0
        w.pending_send = False
        w.manual_send_pending = False
        w.idle_since = 123.0
        w.goal_sent = False
        w.goal_sends = 0
        w.chat_sends = 0
        w.retry_count = 0
        w.network_retry_count = 0
        with mock.patch.object(mod, "is_network_reachable", return_value=True), \
             mock.patch.object(mod, "read_state", return_value=busy_state):
            ok = w._send_message()
        self.assertFalse(ok)
        self.assertIsNone(w.idle_since)
        self.assertFalse(any("Send failed" in m for _, m in logs))
        self.assertTrue(any(p.get("action") == "busy" for k, p in statuses if k == "status"))


if __name__ == "__main__":
    unittest.main()
