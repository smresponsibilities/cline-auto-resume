# -*- coding: utf-8 -*-
"""Unit tests for Cline Auto-Resume's pure detection helpers (no UI Automation).

Run:  py test_cline.py
"""

import datetime as dt
import sys
import os
import tempfile as _logtemp
import atexit as _logexit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cline_auto_continue import (DEFAULT_CONFIG, Node, decide_action,          # noqa: E402
                                 detect_limit_notice, find_prompt, parse_reset_time,
                                 read_state)

import cline_auto_continue as _app
_test_log_dir = _logtemp.TemporaryDirectory()
_logexit.register(_test_log_dir.cleanup)
_app.LOG_PATH = os.path.join(_test_log_dir.name, "test.log")

NOW = dt.datetime(2026, 12, 9, 13, 22, 0)
FAILURES = []


def check(label, cond, got=None):
    if cond:
        print(f"  ok  {label}")
    else:
        FAILURES.append(label)
        print(f"FAIL  {label}  (got: {got!r})")


def node(name="", kind="GroupControl", parent=None, rect=(0, 0, 10, 10)):
    n = Node(name, kind, rect)
    if parent is not None:
        n.parent = parent
        parent.children.append(n)
    return n


# --- 1. parse_reset_time -------------------------------------------------------
check("clock 12h", parse_reset_time("Resets at 2:40 PM", now=NOW)
      == dt.datetime(2026, 12, 9, 14, 40), parse_reset_time("Resets at 2:40 PM", now=NOW))
check("clock 24h", parse_reset_time("resets 21:40", now=NOW)
      == dt.datetime(2026, 12, 9, 21, 40), parse_reset_time("resets 21:40", now=NOW))
check("countdown 4:30", parse_reset_time("Try again in 4:30", now=NOW)
      == NOW + dt.timedelta(minutes=4, seconds=30),
      parse_reset_time("Try again in 4:30", now=NOW))
check("hours+minutes", parse_reset_time("try again in 2 hr 15 min", now=NOW)
      == NOW + dt.timedelta(hours=2, minutes=15),
      parse_reset_time("try again in 2 hr 15 min", now=NOW))
check("seconds not read as hours", parse_reset_time(
      "Rate limiting active for the next 45 seconds", now=NOW)
      == NOW + dt.timedelta(seconds=45),
      parse_reset_time("Rate limiting active for the next 45 seconds", now=NOW))
check("minutes", parse_reset_time("Try again after 30 minutes", now=NOW)
      == NOW + dt.timedelta(minutes=30),
      parse_reset_time("Try again after 30 minutes", now=NOW))
check("no time in plain prose", parse_reset_time("The build finished at last.") is None)
check("stale same-day clock rolls to tomorrow",
      parse_reset_time("Resets at 9:30 AM", now=dt.datetime(2026, 12, 9, 19, 40))
      == dt.datetime(2026, 12, 10, 9, 30),
      parse_reset_time("Resets at 9:30 AM", now=dt.datetime(2026, 12, 9, 19, 40)))

# --- 2. detect_limit_notice ----------------------------------------------------
phrase, reset = detect_limit_notice(
    ["Rate limiting active for the next 45 seconds"], now=NOW)
check("rate-limit notice detected", phrase is not None, phrase)
check("rate-limit gives its reset", reset == NOW + dt.timedelta(seconds=45), reset)

phrase, reset = detect_limit_notice(
    ["API Request Failed", "credit balance is too low", "Buy more credits"], now=NOW)
check("credit-balance notice detected", phrase is not None, phrase)

# --- 3. find_prompt ------------------------------------------------------------
def composer_tree():
    doc = node("Cline", "DocumentControl")
    feed = node("chat messages", "GroupControl", doc)
    node("Here is my plan for the refactor", "TextControl", feed)
    box = node("Type a task...", "EditControl", doc, rect=(10, 500, 600, 540))
    return doc, box

doc, box = composer_tree()
check("prompt by placeholder", find_prompt(list(doc.walk())) is box)

doc2 = node("Cline", "DocumentControl")
node("Search", "EditControl", doc2, rect=(0, 0, 150, 24))          # small, top
box2 = node("", "EditControl", doc2, rect=(10, 500, 600, 540))     # the composer
check("prompt by position fallback", find_prompt(list(doc2.walk())) is box2)

# --- 4. read_state -------------------------------------------------------------
def approval_tree():
    doc, box = composer_tree()
    actions = node("actions", "GroupControl", doc)
    approve = node("Approve", "ButtonControl", actions)
    node("Reject", "ButtonControl", actions)
    return doc, approve, box

doc, approve, box = approval_tree()
state = read_state(doc)
check("approval pair found", state.approve is approve)
check("prompt still found beside approval", state.prompt is box)
check("not busy", not state.busy)

doc2 = node("Cline", "DocumentControl")
node("Auto-approve", "ButtonControl", doc2)               # settings toggle, no Reject beside it
state2 = read_state(doc2)
check("lone approve-looking button is not a prompt", state2.approve is None)

doc3, _ = composer_tree()
errs = node("error", "GroupControl", doc3)
node("Retry", "ButtonControl", errs)
node("API Request Failed: 429 Too Many Requests", "TextControl", errs)
state3 = read_state(doc3)
check("retry button found", state3.retry is not None)
check("429 notice triggers limit", state3.limit_phrase is not None, state3.limit_phrase)

doc4, _ = composer_tree()
node("Resume Task", "ButtonControl", doc4)
state4 = read_state(doc4)
check("resume button found", state4.resume is not None)

doc5, _ = composer_tree()
node("Stop", "ButtonControl", doc5)
check("stop button means busy", read_state(doc5).busy)

doc10, _ = composer_tree()
node("Stop agent", "ButtonControl", doc10)
check("'Stop agent' means busy (desktop app)", read_state(doc10).busy)

doc11, _ = composer_tree()
node("running", "StatusBarControl", doc11)
check("status bar running means busy", read_state(doc11).busy)

doc12 = node("Cline", "DocumentControl")
combo = node("Agent is working... submit to queue another message",
             "ComboBoxControl", doc12, rect=(10, 858, 1134, 900))
node("Thinking level", "ComboBoxControl", doc12, rect=(900, 999, 974, 1020))
check("desktop-app composer is the wide bottom combobox",
      find_prompt(list(doc12.walk())) is combo)

# --- 3b. goal and context detection --------------------------------------------
from cline_auto_continue import (CONTEXT_PHRASES, goal_decision,           # noqa: E402
                                 last_assistant_text, refine_state)

doc13, _ = composer_tree()
node("GOAL REACHED — applied 667 of 667 confirmed", "TextControl", doc13)
check("embedded marker is not completion", not read_state(doc13, "GOAL REACHED").goal_done)
check("no goal marker without one", not read_state(doc13).goal_done)

doc14, _ = composer_tree()
node("API error: prompt is too long for this model", "TextControl", doc14)
check("context-full phrase detected", read_state(doc14).context_phrase is not None)
doc15, _ = composer_tree()
node("We discussed the context window design", "TextControl", doc15)
check("prose about context does not trigger", read_state(doc15).context_phrase is None)

check("goal decision: stop on marker",
      goal_decision("x", True, 3, 30) == "stop_done")
check("goal decision: stop at cap",
      goal_decision("x", False, 30, 30) == "stop_cap")
check("goal decision: continue",
      goal_decision("x", False, 4, 30) == "continue")
check("send cap applies without goal", goal_decision("", False, 99, 2) == "stop_cap")

check("refine scopes signals to the last assistant message",
      refine_state(read_state(doc14), "all quiet, nothing pending").limit_phrase is None)
st_ref = refine_state(read_state(doc14), "API error: prompt is too long for this model")
check("refine keeps a real context error in the tail",
      st_ref.context_phrase is not None)
st_goal = node("Cline", "DocumentControl")
node("Earlier someone quoted: GOAL REACHED", st_goal)
node("task finished, no marker here", st_goal)
check("refine ignores quoted markers from older turns",
      not refine_state(read_state(st_goal),
                       "task finished, no marker here", "GOAL REACHED").goal_done)

# --- 5. decide_action ----------------------------------------------------------
cfg = dict(DEFAULT_CONFIG)

state = read_state(approval_tree()[0])
check("approval approved when auto_approve on",
      decide_action(state, {**cfg, "auto_approve": True})[0] == "approve")
check("approval observed when auto_approve off",
      decide_action(state, cfg)[0] == "observe")

state = read_state(doc4)
check("resume clicked when auto_resume on",
      decide_action(state, cfg)[0] == "resume")
check("resume observed when auto_resume off",
      decide_action(state, {**cfg, "auto_resume": False})[0] == "observe")

state = read_state(doc3)
check("limit takes priority over retry", decide_action(state, cfg)[0] == "wait_limit")
check("disabled retry still respects limit", decide_action(state, {**cfg, "auto_retry": False})[0] == "wait_limit")

doc6, box6 = composer_tree()
state6 = read_state(doc6)
check("idle observed when auto_continue off", decide_action(state6, cfg)[0] == "observe")
check("idle sends when auto_continue on",
      decide_action(state6, {**cfg, "auto_continue": True})[0] == "send")

doc7, _ = composer_tree()
node("Stop", "ButtonControl", doc7)
check("busy turn never interrupted",
      decide_action(read_state(doc7), {**cfg, "auto_continue": True})[0] == "observe")

state8 = read_state(doc4)
state8.limit_phrase, state8.limit_reset = "Usage limit reached", NOW
check("limit beats resume", decide_action(state8, cfg)[0] == "wait_limit")

doc9, _ = composer_tree()
node("Usage limit reached. Resets at 2:40 PM", "TextControl", doc9)
state9 = read_state(doc9)
check("limit waits when nothing else pending",
      decide_action(state9, cfg)[0] == "wait_limit")
check("limit reset parsed from the notice",
      parse_reset_time("Usage limit reached. Resets at 2:40 PM", now=NOW)
      == dt.datetime(2026, 12, 9, 14, 40),
      parse_reset_time("Usage limit reached. Resets at 2:40 PM", now=NOW))
check("state9 carries a reset (wall-clock independent)",
      state9.limit_reset is not None, state9.limit_reset)

phrase, _ = detect_limit_notice(["Cline asked about the usage limit policy"], now=NOW)
check("ordinary mention of 'limit' does not trigger", phrase is None, phrase)

# --- 6. dry run ---------------------------------------------------------------
class FakeWorker:
    def __init__(self, cfg):
        import threading
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.hwnd = 0
        self.lines = []

    def log(self, message, level="info"):
        self.lines.append(message)


from cline_auto_continue import ClineUI                                    # noqa: E402

fake = FakeWorker({**cfg, "dry_run": True})
ui = ClineUI(fake)
bare = node("Approve", "ButtonControl")               # control=None: real click impossible
check("dry-run click reports and does not touch the control",
      ui.click(bare) is True and any("would click" in l for l in fake.lines),
      fake.lines)
check("dry-run send reports and does not touch the control",
      ui.send(bare, "please continue") is True
      and any("would type" in l and "15 characters" in l for l in fake.lines),
      fake.lines)
fake_real = FakeWorker({**cfg, "dry_run": False})
ui_real = ClineUI(fake_real)
try:
    ui_real.click(bare)
    check("real click without a control raises", False)
except Exception:
    check("real click without a control raises", True)

# Safety regressions
from cline_auto_continue import exact_marker, next_model, unique_named, WebviewState, MonitorWorker
import queue

check("exact final marker", exact_marker("Verified\nGOAL REACHED", "GOAL REACHED"))
check("quoted marker rejected", not exact_marker("I will say GOAL REACHED", "GOAL REACHED"))
check("nonfinal marker rejected", not exact_marker("GOAL REACHED\nMore work", "GOAL REACHED"))
check("empty transcript cannot establish goal", not refine_state(WebviewState(goal_done=True), "", "GOAL REACHED").goal_done)
check("normal compaction not context error", CONTEXT_PHRASES.search("auto-compacted") is None)
check("busy wins even with retry", decide_action(WebviewState(busy=True, retry=bare), cfg)[0] == "observe")
check("busy wins even with resume", decide_action(WebviewState(busy=True, resume=bare), cfg)[0] == "observe")
check("freeinference quota recognized", detect_limit_notice(["Daily cost quota exceeded"])[0] is not None)
check("fallback ordered", next_model(["one", "two"], "one") == "two")
check("fallback never wraps", next_model(["one", "two"], "two") is None)
check("unknown model rejected", next_model(["one", "two"], "other") is None)
check("duplicate model labels rejected", next_model(["one", "one"], "one") is None)
check("unique exact control", unique_named([bare], "Approve", ("ButtonControl",)) is bare)
check("duplicate control rejected", unique_named([bare, bare], "Approve", ("ButtonControl",)) is None)
check("dry run default", DEFAULT_CONFIG["dry_run"] is True)
w = MonitorWorker(queue.Queue(), cfg)
w.retry_count = cfg["max_retries"]
w._handle_retry(bare)
check("retry cap stops", w.state == w.IDLE)
w = MonitorWorker(queue.Queue(), cfg)
w.pending_send = True
w._note_activity(WebviewState(busy=True))
check("busy acknowledges prior send", not w.pending_send)
w = MonitorWorker(queue.Queue(), cfg)
w.hwnd = 1
w._send_now()
check("manual resume without claim does not send", w.goal_sends == 0)

w = MonitorWorker(queue.Queue(), cfg)
w.pending_send = True
w.pending_tail = "older response"
w._note_activity(WebviewState(), "new response")
check("fast turn acknowledgement", not w.pending_send and w.goal_acknowledged)
w = MonitorWorker(queue.Queue(), cfg)
w.pending_send = True
w.pending_tail = "same response"
w._note_activity(WebviewState(), "same response")
check("unchanged transcript cannot acknowledge send", w.pending_send)

# Context rollover regressions
from cline_auto_continue import fresh_session_candidate, current_context_error, read_checkpoint
import tempfile
check("hard provider context code", CONTEXT_PHRASES.search("context_length_exceeded") is not None)
check("output token limit is not context overflow", CONTEXT_PHRASES.search("maximum output token limit") is None)
check("no context from missing assistant tail", refine_state(WebviewState(context_phrase="old error"), "").context_phrase is None)
d, composer = composer_tree()
check("fresh empty composer accepted", fresh_session_candidate(d, read_state(d), ""))
check("unreadable composer rejected", not fresh_session_candidate(d, read_state(d), None))
check("draft rejected", not fresh_session_candidate(d, read_state(d), "draft"))
node("Copy assistant message", "ButtonControl", d)
check("old chat rejected", not fresh_session_candidate(d, read_state(d), ""))
d, _ = composer_tree()
err = node("current error", "GroupControl", d)
node("Retry", "ButtonControl", err)
node("context_length_exceeded", "TextControl", err)
check("current retry context overflow", current_context_error(d, read_state(d)) is not None)
d, _ = composer_tree()
node("context_length_exceeded", "TextControl", d)
check("old prose not current error", current_context_error(d, read_state(d)) is None)
with tempfile.TemporaryDirectory() as tmp:
    cp = os.path.join(tmp, "checkpoint.txt")
    check("missing checkpoint rejected", read_checkpoint(cp) == "")
    with open(cp, "w", encoding="utf-8") as f:
        f.write("synthetic checkpoint")
    check("explicit checkpoint loaded", read_checkpoint(cp) == "synthetic checkpoint")
    with open(cp, "w", encoding="utf-8") as f:
        f.write("a" * 24001)
    check("oversized checkpoint rejected", read_checkpoint(cp) == "")
w = MonitorWorker(queue.Queue(), cfg)
w.pending_send = True
w._note_activity(WebviewState(retry=bare))
check("API failure releases pending acknowledgement to recovery", not w.pending_send)

# Full simulated context rollover, not just individual helper functions.
from unittest.mock import patch
from cline_auto_continue import apply_current_errors
d, _ = composer_tree()
err = node("error", "GroupControl", d)
node("Retry", "ButtonControl", err)
node("Daily quota exceeded", "TextControl", err)
st = apply_current_errors(d, refine_state(read_state(d), "previous normal response"))
check("current quota overrides old assistant tail", st.limit_phrase is not None)
d, _ = composer_tree()
err = node("error", "GroupControl", d)
node("Retry", "ButtonControl", err)
node("401 Unauthorized", "TextControl", err)
check("authentication error detected", apply_current_errors(d, read_state(d)).auth_error)
d, _ = composer_tree()
node("Edit user message", "ButtonControl", d)
check("existing user-only chat rejected as fresh", not fresh_session_candidate(d, read_state(d), ""))

class RolloverUI:
    def __init__(self, old, new, navigate=True):
        self.old, self.new, self.navigate = old, new, navigate
        self.clicked = []
        self.sent = []

    def snapshot(self):
        return self.new if self.clicked and self.navigate else self.old

    def webview_root(self, root):
        return root

    def click(self, control):
        self.clicked.append(control.name)

    def _value(self, control):
        return ""

    def send(self, control, message):
        self.sent.append(message)

def rollover_fixture():
    old, _ = composer_tree()
    node("Copy assistant message", "ButtonControl", old, rect=(0, 100, 10, 110))
    node("New session", "ButtonControl", old)
    err = node("error", "GroupControl", old)
    node("Retry", "ButtonControl", err)
    node("context_length_exceeded", "TextControl", err)
    new = node("Cline", "DocumentControl")
    node("Type a task...", "EditControl", new, rect=(10, 500, 600, 540))
    return old, new

with tempfile.TemporaryDirectory() as tmp:
    cp = os.path.join(tmp, "safe-progress.txt")
    with open(cp, "w", encoding="utf-8") as f:
        f.write("synthetic progress checkpoint")
    for navigation in (True, False):
        old, new = rollover_fixture()
        w = MonitorWorker(queue.Queue(), {**cfg, "dry_run": False,
                          "goal": "synthetic goal", "handover_checkpoint_path": cp,
                          "new_session_wait_s": 5})
        w.ui = RolloverUI(old, new, navigation)
        w.state = w.MONITORING
        ticks = iter(range(1000))
        with patch("cline_auto_continue.time.monotonic", side_effect=lambda: next(ticks)), \
             patch.object(w._stop_event, "wait", return_value=False):
            w._handover(read_state(old))
        if navigation:
            check("hard overflow rolls over exactly once", w.ui.clicked == ["New session"] and len(w.ui.sent) == 1)
            check("goal and checkpoint carried forward", bool(w.ui.sent) and "synthetic goal" in w.ui.sent[0] and "synthetic progress checkpoint" in w.ui.sent[0])
            check("new chat consumes campaign budget", w.goal_sends == 1 and w.handover_count == 1 and w.pending_send)
        else:
            check("failed navigation never sends into old chat", len(w.ui.sent) == 0 and w.state == w.IDLE)

    old, new = rollover_fixture()
    w = MonitorWorker(queue.Queue(), {**cfg, "dry_run": False, "handover_checkpoint_path": ""})
    w.ui = RolloverUI(old, new)
    w._handover(read_state(old))
    check("hard overflow without checkpoint preserves old chat", not w.ui.clicked and not w.ui.sent)

from cline_auto_continue import host_window_label
bounds = (0,0,1000,700)
check("desktop real host labeled", host_window_label("cline-app.exe", "Tauri Window", "", bounds) == "Cline Desktop")
check("Tao helper excluded", host_window_label("cline-app.exe", "Tao Thread Event Target", "", bounds) is None)
check("Cline helper excluded", host_window_label("cline-app.exe", "bot.cline.app-sic", "", bounds) is None)
check("tiny window excluded", host_window_label("cline-app.exe", "Tauri Window", "", (0,0,10,10)) is None)
check("VS Code correctly labeled", host_window_label("code.exe", "Chrome_WidgetWin_1", "project", bounds) == "VS Code — project")

from cline_auto_continue import long_run_options
preset = long_run_options(True)
check("long run preset runtime and send budget", preset["max_run_minutes"] == 900 and preset["goal_max_sends"] == 500)
check("long run preset quick continuation", preset["idle_quiet_s"] == 30 and preset["scan_interval_s"] == 10)
check("long run preset bounded recoveries", preset["max_retries"] == 3 and preset["max_handovers"] == 10)
check("long run preset requires live opt in", preset["dry_run"] and not preset["auto_approve"] and not preset["auto_handover"] and not preset["auto_model_switch"])
check("long run preset does not overwrite goal or checkpoint", not any(k in preset for k in ("goal","message","handover_checkpoint_path","model_fallback_labels")))
check("quota recovery explicit per provider", preset["freeinference_daily_reset"] and not long_run_options(False)["freeinference_daily_reset"])
check("RAM warning adjusted", preset["minimum_free_ram_mib"] == 1400)


# Focus regression: the desktop composer is often a ComboBox containing an Edit.
from cline_auto_continue import focused_composer_control, BeforeWriteDeferred
class FocusControl:
    def __init__(self, identity, kind="EditControl", parent=None, focused=True):
        self.identity, self.ControlTypeName, self.parent = identity, kind, parent
        self.HasKeyboardFocus = focused
    def GetRuntimeId(self):
        return self.identity
    def GetParentControl(self):
        return self.parent

combo = FocusControl([1], "ComboBoxControl", focused=False)
child = FocusControl([2], parent=combo)
check("focused editable child accepted", focused_composer_control(combo, child) is child)
check("unrelated edit rejected", focused_composer_control(combo, FocusControl([3])) is None)
check("noneditable descendant rejected", focused_composer_control(combo, FocusControl([3], "ButtonControl", combo)) is None)
check("unfocused child rejected", focused_composer_control(combo, FocusControl([2], parent=combo, focused=False)) is None)
check("missing runtime ID rejected", focused_composer_control(FocusControl([]), child) is None)
check("direct focus accepted", focused_composer_control(child, child) is child)

# Exercise the worker's actual bounded before-write recovery and uncertainty path.
class SendFixture:
    def __init__(self, failure):
        self.doc, self.prompt = composer_tree()
        self.failure = failure
        self.attempts = 0
    def snapshot(self):
        return self.doc
    def webview_root(self, root):
        return root
    def send(self, prompt, message):
        self.attempts += 1
        if self.failure:
            raise self.failure("synthetic send failure")

w = MonitorWorker(queue.Queue(), {**cfg, "dry_run": False})
w.state, w.claim = w.MONITORING, object()
w.ui = SendFixture(BeforeWriteDeferred)
with patch.object(w, "_stop_watching", side_effect=lambda: setattr(w,"state",w.IDLE)):
    w._send_message()
    check("pre-write failure clears pending and remains monitoring", not w.pending_send and w.state == w.MONITORING and w.goal_sends == 0)
    w._send_message()
    check("focus retry cooldown enforced", w.ui.attempts == 1)
    w.focus_retry_at = 0
    w._send_message()
    w.focus_retry_at = 0
    w._send_message()
    check("third pre-write failure pauses without sending", w.state == w.MONITORING and w.focus_paused and w.ui.attempts == 3 and w.goal_sends == 0)
    w.focus_retry_at = 0
    w._send_message()
    check("paused focus cannot replay", w.ui.attempts == 3)
w = MonitorWorker(queue.Queue(), {**cfg, "dry_run": False})
w.state, w.claim = w.MONITORING, object()
w.ui = SendFixture(RuntimeError)
with patch.object(w, "_stop_watching", side_effect=lambda: setattr(w,"state",w.IDLE)):
    w._send_message()
check("uncertain write still stops without replay", w.pending_send and w.state == w.IDLE and w.goal_sends == 0)
w = MonitorWorker(queue.Queue(), {**cfg, "dry_run": False})
w.state, w.claim = w.MONITORING, object()
w.ui = SendFixture(None)
w.focus_deferrals = 2
check("successful send resets focus retries", w._send_message() and w.focus_deferrals == 0 and w.goal_sends == 1)

# Overnight recovery: delayed acknowledgements and missing accessibility never replay.
w = MonitorWorker(queue.Queue(), {**cfg, "dry_run": False})
w.state, w.claim = w.MONITORING, object()
w.ui = SendFixture(None)
w.pending_send, w.pending_tail, w.pending_since = True, "old", -10000
with patch("cline_auto_continue.last_assistant_text", return_value="old"):
    w._scan()
    check("late ack waits without stopping or sending", w.pending_send and w.ack_warned and w.state == w.MONITORING and w.ui.attempts == 0)
with patch("cline_auto_continue.last_assistant_text", return_value="new response"):
    w._scan()
    check("late ack releases pending", not w.pending_send and not w.ack_warned)
w = MonitorWorker(queue.Queue(), cfg)
w.ui = SendFixture(None)
w.ui.webview_root = lambda root: None
w._scan()
check("missing UI reports observation without action", w.scan_missing_since is not None and w.ui.attempts == 0)
check("test worker log isolated", w.log_path == _app.LOG_PATH and "test.log" in w.log_path)

# Independent heartbeat guard (no native UI required).
w = MonitorWorker(queue.Queue(), cfg)
w.state = w.MONITORING
w.last_heartbeat = 100
check("healthy watcher not latched", not w.check_heartbeat(now=159))
check("hung watcher latches at deadline", w.check_heartbeat(now=160) and w._stop_event.is_set())
w.heartbeat()
check("late native return does not rearm", w.check_heartbeat() and w.watchdog_latched)
w = MonitorWorker(queue.Queue(), cfg)
w.last_heartbeat = 0
check("idle worker not flagged as active stall", not w.check_heartbeat(now=1000))

print()
if FAILURES:
    print(f"{len(FAILURES)} test(s) FAILED")
    raise SystemExit(1)
print("all tests passed")

