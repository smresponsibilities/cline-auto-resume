# -*- coding: utf-8 -*-
"""Unit tests for Cline Auto-Resume's pure detection helpers (no UI Automation).

Run:  py test_cline.py
"""

import datetime as dt
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cline_auto_continue as _cac_log_guard  # noqa: E402
_TEST_LOG_FD, _TEST_LOG_PATH = tempfile.mkstemp(prefix="cline_test_", suffix=".log")
os.close(_TEST_LOG_FD)
_cac_log_guard.LOG_PATH = _TEST_LOG_PATH

_TEST_SLOTS_FD, _TEST_SLOTS_PATH = tempfile.mkstemp(prefix="cline_slots_", suffix=".json")
os.close(_TEST_SLOTS_FD)
_cac_log_guard._SLOT_GATE = _cac_log_guard._ConcurrentSlotGate(_TEST_SLOTS_PATH)

from cline_auto_continue import (DEFAULT_CONFIG, Node, decide_action,          # noqa: E402
                                 detect_limit_notice, find_prompt, parse_reset_time,
                                 read_state)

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
    check("third pre-write failure stops without sending", w.state == w.IDLE and w.ui.attempts == 3 and w.goal_sends == 0)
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

# UserBusyDeferred waits for idle/draft without burning focus retries.
from cline_auto_continue import UserBusyDeferred, read_uia_tree
w = MonitorWorker(queue.Queue(), {**cfg, "dry_run": False})
w.state, w.claim = w.MONITORING, object()
w.ui = SendFixture(UserBusyDeferred)
with patch.object(w, "_stop_watching", side_effect=lambda: setattr(w, "state", w.IDLE)):
    for _ in range(5):
        w.focus_retry_at = 0
        w._send_message()
check("UserBusyDeferred never trips focus stop cap", w.state == w.MONITORING and w.focus_deferrals == 0 and w.ui.attempts == 5)

# read_uia_tree scales past 30k nodes and skips AriaRole COM reads on leaves.
role_reads = {"TextControl": 0, "AlertControl": 0}
class _Rect:
    left, top, right, bottom = 0, 0, 10, 10
class _FakeCtrl:
    def __init__(self, ctype, name=""):
        self.ControlTypeName = ctype
        self.Name = name
        self.BoundingRectangle = _Rect()
    @property
    def AriaRole(self):
        role_reads[self.ControlTypeName] = role_reads.get(self.ControlTypeName, 0) + 1
        return "alert" if self.ControlTypeName == "AlertControl" else ""
class _FakeAuto:
    @staticmethod
    def WalkControl(win, includeTop=False, maxDepth=130):
        yield (_FakeCtrl("DocumentControl", "Cline"), 0)
        yield (_FakeCtrl("AlertControl", "rate limit"), 1)
        for idx in range(35005):
            yield (_FakeCtrl("TextControl", f"line {idx}"), 1)
with patch.dict("sys.modules", {"uiautomation": _FakeAuto}):
    big_tree = read_uia_tree(object())
check("read_uia_tree accepts 35k+ nodes", sum(1 for _ in big_tree.walk()) > 35000)
check("read_uia_tree skips AriaRole on TextControl", role_reads["TextControl"] == 0 and role_reads["AlertControl"] == 1)

# Network outage detection and offline recovery
from cline_auto_continue import NETWORK_ERROR
net_doc = node("Cline", "DocumentControl")
net_err = node("alert", "AlertControl", net_doc)
node("Network error: Failed to fetch", "TextControl", net_err)
net_retry = node("Retry Request", "ButtonControl", net_err)
net_state = apply_current_errors(net_doc, read_state(net_doc))
check("network retry label & error detected", net_state.retry is net_retry and net_state.network_error)

wn = MonitorWorker(queue.Queue(), {**cfg, "max_retries": 3, "max_network_retries": 10, "dry_run": False})
wn.state, wn.claim = wn.MONITORING, object()
class _ClickRec:
    def __init__(self): self.clicks = 0
    def click(self, b): self.clicks += 1
wn.ui = _ClickRec()
with patch("cline_auto_continue.is_network_reachable", return_value=False):
    wn._handle_retry(net_retry, net_state)
check("offline network waits without clicking or stopping", wn.state == wn.MONITORING and wn.ui.clicks == 0 and wn.network_retry_count == 0)
with patch("cline_auto_continue.is_network_reachable", return_value=True):
    for _ in range(5):
        wn.retry_wait_until = 0
        wn._handle_retry(net_retry, net_state)
check("network retries survive past max_retries=3", wn.state == wn.MONITORING and wn.ui.clicks == 5 and wn.network_retry_count == 5)

wn_send = MonitorWorker(queue.Queue(), {**cfg, "dry_run": False, "network_probe_on_send": True})
wn_send.state, wn_send.claim = wn_send.MONITORING, object()
wn_send.ui = SendFixture(None)
with patch("cline_auto_continue.is_network_reachable", return_value=False):
    sent_ok = wn_send._send_message()
check("offline start/continue defers safely without stopping", not sent_ok and wn_send.state == wn_send.MONITORING and wn_send.ui.attempts == 0)

# Project workspace binding, UIA context % meter, split-pane isolation, draft normalization, and RAM gating
from cline_auto_continue import _drafts_match, active_chat_left, find_new_session_button, parse_context_pct, parse_workspace_name
split_doc = node("Cline", "DocumentControl")
node("Continue high-volume... 1d", "ButtonControl", split_doc, rect=(46, 343, 525, 381))
node("Delete...", "ButtonControl", split_doc, rect=(491, 347, 520, 376))
node("Copy assistant message", "ButtonControl", split_doc, rect=(641, 200, 674, 233))
node("New session", "ButtonControl", split_doc, rect=(1677, 12, 1711, 46))
node("Workspace Jobscraper-next, branch main", "ButtonControl", split_doc, rect=(1370, 1002, 1774, 1031))
node("Context window: 780,000 of 10,00,000 tokens used (78%)", "ButtonControl", split_doc, rect=(1773, 999, 1807, 1033))
split_prompt = node("Type a task...", "ComboBoxControl", split_doc, rect=(636, 858, 1760, 882))
split_state = read_state(split_doc)
check("workspace and context pct extracted from Cline Desktop UIA",
      split_state.workspace == "Jobscraper-next" and split_state.context_pct == 78)
check("active_chat_left isolates split pane from left history sidebar",
      active_chat_left(split_prompt) == 596 and find_new_session_button(split_doc.walk(), active_chat_left(split_prompt)).name == "New session")
check("_drafts_match normalizes CRLF vs LF safely",
      _drafts_match("line1\r\nline2  \r\n", "line1\nline2\n"))

wb = MonitorWorker(queue.Queue(), {**cfg, "project_name": "Jobscraper-next", "dry_run": False})
wb.state, wb.claim = wb.MONITORING, object()
other_doc = node("Cline", "DocumentControl")
node("Workspace OtherRepo, branch main", "ButtonControl", other_doc, rect=(1370, 1002, 1774, 1031))
node("Type a task...", "ComboBoxControl", other_doc, rect=(636, 858, 1760, 882))
wb.ui = SendFixture(None)
wb.ui.doc = other_doc
check("bound project blocks actions when active workspace differs", not wb._workspace_ok(read_state(other_doc)))

wr = MonitorWorker(queue.Queue(), {**cfg, "pause_on_low_ram": True, "minimum_free_ram_mib": 1400, "resume_free_ram_mib": 1500})
wr.free_ram_mib, wr.low_ram = 1250, True
check("low RAM pauses idle continuation", not wr._ram_allows_action() and wr.ram_wait_logged)
wr.free_ram_mib, wr.low_ram = 1440, False
check("hysteresis holds until free RAM hits resume threshold", not wr._ram_allows_action() and wr.ram_wait_logged)
wr.free_ram_mib, wr.low_ram = 1520, False
check("RAM recovery automatically unblocks continuation", wr._ram_allows_action() and not wr.ram_wait_logged)

# Stale 'Agent is working...' placeholder must NOT mark busy when 'Send message' button is visible
from cline_auto_continue import _parse_cli_args
stale_doc = node("Cline", "DocumentControl")
node("Agent is working... submit to queue another message", "ComboBoxControl", stale_doc, rect=(636, 858, 1760, 882))
node("Send message", "ButtonControl", stale_doc, rect=(1768, 942, 1797, 971))
check("visible Send message overrides stale working placeholder", not read_state(stale_doc).busy)
cli_parsed = _parse_cli_args(["--autostart", "--project=Jobscraper-next", "--hwnd", "12345"])
check("CLI args support concurrent hwnd and project binding",
      cli_parsed["autostart"] and cli_parsed["project"] == "Jobscraper-next" and cli_parsed["hwnd"] == 12345)

# Minimized window emits throttled host_minimized status instead of spamming UIA traceback,
# and opt-in restore_minimized_when_idle triggers ShowWindow(hwnd, 9) only when idle.
import cline_auto_continue as cac_mod
orig_iconic, orig_show = cac_mod.user32.IsIconic, cac_mod.user32.ShowWindow
try:
    q1 = queue.Queue()
    wm = MonitorWorker(q1, {**cfg, "restore_minimized_when_idle": False})
    wm.hwnd, wm.state, wm.claim = 77777, wm.MONITORING, object()
    wm._last_hidden_warn_at = 0.0
    cac_mod.user32.IsIconic = lambda h: 1
    restored = []
    cac_mod.user32.ShowWindow = lambda h, cmd: restored.append((h, cmd)) or 1
    wm._scan()
    evts = []
    while not q1.empty():
        evts.append(q1.get_nowait())
    check("minimized host emits host_minimized status without restoring by default",
          any(k == "status" and v.get("action") == "host_minimized" for k, v in evts) and not restored)

    q2 = queue.Queue()
    wm2 = MonitorWorker(q2, {**cfg, "restore_minimized_when_idle": True})
    wm2.hwnd, wm2.state, wm2.claim = 77778, wm2.MONITORING, object()
    wm2.guard = type("G", (), {"user_busy": staticmethod(lambda: False)})()
    wm2.ui = SendFixture(None)
    wm2.ui.doc = other_doc
    wm2._scan()
    check("opt-in restore_minimized_when_idle calls ShowWindow SW_RESTORE when idle",
          restored == [(77778, 9)])
finally:
    cac_mod.user32.IsIconic, cac_mod.user32.ShowWindow = orig_iconic, orig_show

# Network outage cap enters cooldown instead of killing overnight watcher when stop_on_network_cap=False
wn_cool = MonitorWorker(queue.Queue(), {**cfg, "max_network_retries": 2, "stop_on_network_cap": False, "retry_wait_s": 180, "dry_run": False})
wn_cool.state, wn_cool.claim = wn_cool.MONITORING, object()
wn_cool.network_retry_count = 2
wn_cool.ui = _ClickRec()
with patch("cline_auto_continue.is_network_reachable", return_value=True):
    wn_cool._handle_retry(net_retry, net_state)
check("network cap cooldown keeps watcher MONITORING when stop_on_network_cap=False",
      wn_cool.state == wn_cool.MONITORING and wn_cool.retry_wait_until > 0 and wn_cool.network_retry_count == 0)

# Stuck busy stream triggers Stop agent below handover_context_pct when unchanged >= max_busy_minutes
wb_stuck = MonitorWorker(queue.Queue(), {**cfg, "project_name": "Jobscraper-next", "handover_context_pct": 68, "max_busy_minutes": 10, "dry_run": False})
wb_stuck.state, wb_stuck.claim = wb_stuck.MONITORING, object()
wb_stuck.busy_since = 0.0
wb_stuck.busy_tail = ""
stuck_doc = node("Cline", "DocumentControl")
node("Workspace Jobscraper-next, branch main", "ButtonControl", stuck_doc, rect=(1370, 1002, 1774, 1031))
node("Context window: 300,000 of 1,000,000 tokens used (30%)", "ButtonControl", stuck_doc, rect=(1773, 999, 1807, 1033))
node("Stop agent", "ButtonControl", stuck_doc, rect=(1768, 942, 1797, 971))
node("Agent is working...", "ComboBoxControl", stuck_doc, rect=(636, 858, 1760, 882))
wb_stuck.ui = SendFixture(None)
wb_stuck.ui.doc = stuck_doc
wb_stuck.ui.clicks = 0
wb_stuck.ui.click = lambda b: setattr(wb_stuck.ui, "clicks", wb_stuck.ui.clicks + 1)
orig_iconic2 = cac_mod.user32.IsIconic
try:
    cac_mod.user32.IsIconic = lambda h: 0
    with patch("time.monotonic", return_value=700.0):
        wb_stuck._scan()
finally:
    cac_mod.user32.IsIconic = orig_iconic2
check("max_busy_minutes unstucks frozen stream even below context threshold",
      wb_stuck.ui.clicks == 1 and wb_stuck.busy_since is None)

check("GetWindowTextW has strict 3-arg ctypes signature preventing access violation",
      list(getattr(cac_mod.user32.GetWindowTextW, "argtypes", []) or []) == [cac_mod.ctypes.wintypes.HWND, cac_mod.ctypes.wintypes.LPWSTR, cac_mod.ctypes.c_int]
      and callable(cac_mod.enum_vscode_windows)
      and "GetWindowTextW(buf" not in open(os.path.join(os.path.dirname(cac_mod.__file__), "cline_auto_continue.py"), encoding="utf-8").read())

# 2-concurrent slot gate, cloaked virtual-desktop host guard, and repeat-row anti-stall guidance
_cac_log_guard._SLOT_GATE.release(os.getpid(), None)
_cac_log_guard._SLOT_GATE.release(os.getpid(), 111)
_cac_log_guard._SLOT_GATE.release(os.getpid(), 222)
_cac_log_guard._SLOT_GATE.release(os.getpid(), 333)
ok1, c1 = _cac_log_guard._SLOT_GATE.acquire(os.getpid(), 111, max_slots=2)
ok2, c2 = _cac_log_guard._SLOT_GATE.acquire(os.getpid(), 222, max_slots=2)
ok3, c3 = _cac_log_guard._SLOT_GATE.acquire(os.getpid(), 333, max_slots=2)
_cac_log_guard._SLOT_GATE.release(os.getpid(), 111)
ok3_after, _ = _cac_log_guard._SLOT_GATE.acquire(os.getpid(), 333, max_slots=2)
_cac_log_guard._SLOT_GATE.release(os.getpid(), 222)
_cac_log_guard._SLOT_GATE.release(os.getpid(), 333)
check("2-concurrent LLM slot gate blocks 3rd concurrent turn until a slot frees",
      ok1 and ok2 and not ok3 and c3 == 2 and ok3_after, (ok1, ok2, ok3, c3, ok3_after))

q_ram = queue.Queue()
w_ram = MonitorWorker(q_ram, cac_mod.load_config(defaults=cac_mod.DEFAULT_CONFIG))
w_ram.command("ram_sample", (1320, False))
check("ram_sample telemetry bypasses cmds queue so idle sends cannot false-abort",
      w_ram.free_ram_mib == 1320 and not w_ram.low_ram and w_ram.cmds.empty())

qc = queue.Queue()
wc = MonitorWorker(qc, {**cfg})
wc.hwnd, wc.state, wc.claim = 88888, wc.MONITORING, object()
wc._last_hidden_warn_at = 0.0
orig_cloaked = cac_mod.is_window_cloaked
try:
    cac_mod.is_window_cloaked = lambda h: True
    wc._scan()
finally:
    cac_mod.is_window_cloaked = orig_cloaked
ev_c = []
while not qc.empty():
    ev_c.append(qc.get_nowait())
check("cloaked host on inactive Virtual Desktop emits host_cloaked cleanly",
      any(k == "status" and v.get("action") == "host_cloaked" for k, v in ev_c))

ws_worker = MonitorWorker(queue.Queue(), {**cfg, "workspace_dir": "D:\\Jobscraper-next", "intelligent_supervision": True})
fake_tail = "Working on harvest_1797508263450_abc123 NEEDS_2_REQUIRED"
with patch("subprocess.run", side_effect=OSError("skip")):
    n1, done1 = ws_worker._collect_supervisor_guidance(fake_tail)
    n2, done2 = ws_worker._collect_supervisor_guidance(fake_tail)
check("supervisor detects repeated stuck row and injects --park instruction",
      "--park harvest_1797508263450_abc123" in n2 and not done2)

# Bound Cline Desktop window ("Cline v0.0.52") falls back to process cmdline when UIA workspace missing
wb_desk = MonitorWorker(queue.Queue(), {**cfg, "project_name": "Jobscraper-next"})
wb_desk.hwnd = 55555
desk_no_ws = read_state(other_doc)
desk_no_ws = type(desk_no_ws)(**{**desk_no_ws.__dict__, "workspace": None})
orig_title, orig_exe, orig_cmd = wb_desk._window_title, cac_mod.process_exe_name, cac_mod._window_process_cmdline
try:
    wb_desk._window_title = lambda h: "Cline v0.0.52"
    cac_mod.process_exe_name = lambda pid: "cline-app.exe"
    cac_mod._window_process_cmdline = lambda h: '"D:\\Cline\\cline-app.exe" D:\\Jobscraper-next'
    check("Cline Desktop cmdline fallback binds Jobscraper-next without UIA workspace pill", wb_desk._workspace_ok(desk_no_ws))
    cac_mod._window_process_cmdline = lambda h: '"D:\\Cline\\cline-app.exe" D:\\OtherRepo'
    check("Cline Desktop cmdline mismatch still blocks wrong project", not wb_desk._workspace_ok(desk_no_ws))
finally:
    wb_desk._window_title, cac_mod.process_exe_name, cac_mod._window_process_cmdline = orig_title, orig_exe, orig_cmd

# Pre-navigation UserBusyDeferred during _handover preserves MONITORING and rolls back counters.
wh = MonitorWorker(queue.Queue(), {**cfg, "project_name": "Jobscraper-next", "auto_handover": True, "handover_context_pct": 68, "prefer_fresh_handover": True, "handover_checkpoint_path": "", "dry_run": False})
wh.hwnd, wh.state, wh.claim = 55556, wh.MONITORING, object()
wh.ui = SendFixture(UserBusyDeferred)
wh.ui.doc = split_doc
with patch.object(wh, "_stop_watching", side_effect=lambda: setattr(wh, "state", wh.IDLE)):
    wh._handover(refine_state(read_state(split_doc), ""))
check("pre-navigation UserBusyDeferred in _handover stays MONITORING without burning budget",
      wh.state == wh.MONITORING and not wh.handover_active and wh.handover_attempts == 0 and wh.goal_sends == 0 and wh.handover_count == 0 and wh.focus_retry_at > 0)

# _focus_window attaches thread input when bare SetForegroundWindow stays blocked
wf = MonitorWorker(queue.Queue(), {**cfg})
attach_calls = []
fg_holder = {"hwnd": 11111, "attached": False}
with patch.object(cac_mod.user32, "GetForegroundWindow", side_effect=lambda: fg_holder["hwnd"]), \
     patch.object(cac_mod.user32, "IsIconic", return_value=0), \
     patch.object(cac_mod.user32, "GetWindowThreadProcessId", return_value=2222), \
     patch.object(cac_mod.kernel32, "GetCurrentThreadId", return_value=3333), \
     patch.object(cac_mod.user32, "AttachThreadInput", side_effect=lambda a, b, f: (attach_calls.append((a, b, f)), fg_holder.__setitem__("attached", bool(f)))[1] or True), \
     patch.object(cac_mod.user32, "BringWindowToTop", return_value=1), \
     patch.object(cac_mod.user32, "SetForegroundWindow", side_effect=lambda h: fg_holder.__setitem__("hwnd", h) if fg_holder["attached"] else 0), \
     patch("cline_auto_continue.time.sleep"):
    wf._focus_window(44444)
check("_focus_window uses AttachThreadInput and detaches cleanly when background focus fails",
      fg_holder["hwnd"] == 44444 and attach_calls == [(3333, 2222, True), (3333, 2222, False)])

# Headless attach: session activity guard, 2-slot reservation across projects, NDJSON parsing, and fallback execution
from cline_auto_continue import (build_headless_prompt, find_cline_cli,
                                 parse_cli_json_line, session_activity_for_workspace)
import io, json as _json

with tempfile.TemporaryDirectory() as s_tmp:
    ws_job = os.path.join(s_tmp, "Jobscraper-next")
    ws_other = os.path.join(s_tmp, "Earlier")
    os.makedirs(ws_job)
    os.makedirs(ws_other)
    # 1. Recent non-target active turn counts toward other_busy_count; completed target stays idle after quiet_s
    s_other_dir = os.path.join(s_tmp, "session_other")
    s_job_dir = os.path.join(s_tmp, "session_job")
    os.makedirs(s_other_dir)
    os.makedirs(s_job_dir)
    with open(os.path.join(s_other_dir, "session_other.json"), "w", encoding="utf-8") as f:
        _json.dump({"session_id": "s_other", "cwd": ws_other}, f)
    other_msg = os.path.join(s_other_dir, "session_other.messages.json")
    with open(other_msg, "w", encoding="utf-8") as f:
        _json.dump({"messages": [{"role": "user", "content": []}]}, f)
    with open(os.path.join(s_job_dir, "session_job.json"), "w", encoding="utf-8") as f:
        _json.dump({"session_id": "s_job", "cwd": ws_job}, f)
    job_msg = os.path.join(s_job_dir, "session_job.messages.json")
    with open(job_msg, "w", encoding="utf-8") as f:
        _json.dump({"messages": [{"role": "assistant", "content": [{"type": "text", "text": "Done"}]}]}, f)
    now_t = time.time() if "time" in globals() else __import__("time").time()
    os.utime(other_msg, (now_t - 5, now_t - 5))
    os.utime(job_msg, (now_t - 45, now_t - 45))
    act_idle = session_activity_for_workspace(ws_job, sessions_dir=s_tmp, now=now_t, quiet_s=30)
    check("session_activity ignores idle target and counts active other workspace",
          not act_idle["target_busy"] and act_idle["other_busy_count"] == 1, act_idle)
    # 2. Target with trailing tool_use stays busy even past quiet_s
    with open(job_msg, "w", encoding="utf-8") as f:
        _json.dump({"messages": [{"role": "assistant", "content": [{"type": "tool_use", "name": "run_commands"}]}]}, f)
    os.utime(job_msg, (now_t - 60, now_t - 60))
    act_busy = session_activity_for_workspace(ws_job, sessions_dir=s_tmp, now=now_t, quiet_s=30)
    check("session_activity detects mid-tool desktop turn",
          act_busy["target_busy"] and act_busy["target_session_id"] == "s_job", act_busy)
    # External slot reservation honors max_concurrent_requests=2 cleanly
    _cac_log_guard._SLOT_GATE.release(os.getpid(), 444)
    _cac_log_guard._SLOT_GATE.release(os.getpid(), 555)
    ok_res1, cnt_res1 = _cac_log_guard._SLOT_GATE.acquire(os.getpid(), 444, max_slots=2, reserve_external=1)
    ok_res2, cnt_res2 = _cac_log_guard._SLOT_GATE.acquire(os.getpid(), 555, max_slots=2, reserve_external=1)
    _cac_log_guard._SLOT_GATE.release(os.getpid(), 444)
    check("slot gate reserves active external Earlier request toward max=2",
          ok_res1 and cnt_res1 == 2 and not ok_res2, (ok_res1, cnt_res1, ok_res2, cnt_res2))
    # NDJSON parser & prompt builder
    ev_text = parse_cli_json_line('{"type":"agent_event","event":{"type":"content_end","contentType":"text","text":"GOAL REACHED"}}')
    ev_tok = parse_cli_json_line('{"type":"agent_event","event":{"type":"usage","totalInputTokens":12345}}')
    ev_err = parse_cli_json_line('{"type":"error","message":"429 too many requests"}')
    check("parse_cli_json_line extracts text, tokens, and error",
          ev_text["text"] == "GOAL REACHED" and ev_tok["input_tokens"] == 12345 and "429" in ev_err["error"])
    built = build_headless_prompt({"goal": "G100", "goal_done_marker": "GOAL REACHED", "message": "Loop", "handover_checkpoint_path": "cp.md"}, "[SUPERVISOR] x", "prev")
    check("build_headless_prompt includes supervisor, checkpoint, goal, and instructions",
          "[SUPERVISOR] x" in built and "prev" in built and "G100" in built and "cp.md" in built and "Loop" in built)
    # Wrong-project desktop UI falls back seamlessly to mocked headless cline-cli turn without SetForegroundWindow
    fake_cli = os.path.join(s_tmp, "cline-cli.exe")
    with open(fake_cli, "w", encoding="utf-8") as f:
        f.write("stub")
    class _FakeProc:
        def __init__(self):
            self.stdout = io.StringIO('{"type":"agent_event","event":{"type":"usage","totalInputTokens":777}}\n{"type":"run_result","finishReason":"completed","text":"ok"}\n')
            self.stderr = io.StringIO("")
        def poll(self): return 0
        def wait(self): return 0
    fg_calls = []
    q_hl = queue.Queue()
    wh_cli = MonitorWorker(q_hl, {
        **cfg, "project_name": "Jobscraper-next", "workspace_dir": ws_job, "headless_attach": True,
        "headless_cli_path": fake_cli, "headless_sessions_dir": s_tmp, "dry_run": False, "auto_continue": True, "idle_quiet_s": 1,
    })
    wh_cli.hwnd, wh_cli.state, wh_cli.claim = 99991, wh_cli.MONITORING, object()
    wh_cli.idle_since = __import__("time").monotonic() - 10
    wh_cli.ui = SendFixture(None)
    wh_cli.ui.doc = other_doc  # UI shows "OtherRepo", NOT "Jobscraper-next"
    with open(job_msg, "w", encoding="utf-8") as f:
        _json.dump({"messages": [{"role": "assistant", "content": [{"type": "text", "text": "done"}]}]}, f)
    os.utime(job_msg, (now_t - 60, now_t - 60))
    os.utime(other_msg, (now_t - 90, now_t - 90))
    with patch.object(cac_mod.user32, "IsIconic", return_value=0), \
         patch.object(cac_mod.user32, "IsWindow", return_value=1), \
         patch.object(cac_mod.user32, "IsWindowVisible", return_value=1), \
         patch.object(cac_mod, "is_window_cloaked", return_value=False), \
         patch.object(cac_mod.user32, "SetForegroundWindow", side_effect=lambda h: fg_calls.append(h) or 1), \
         patch.object(wh_cli, "_run_supervisor_maintenance"), \
         patch.object(wh_cli, "_collect_supervisor_guidance", return_value=("", False)), \
         patch("cline_auto_continue.subprocess.Popen", return_value=_FakeProc()) as popen_mock:
        # 3a. Active background desktop session in Jobscraper-next must defer headless launch
        os.utime(job_msg, (now_t - 5, now_t - 5))
        wh_cli._scan()
        held_while_desktop_active = (not popen_mock.called)
        # 3b. Once background desktop session goes idle, headless cline-cli attaches without touching Earlier window
        os.utime(job_msg, (now_t - 60, now_t - 60))
        wh_cli.idle_since = __import__("time").monotonic() - 10
        wh_cli._scan()
        if wh_cli._headless_thread is not None:
            wh_cli._headless_thread.join(timeout=5)
    wh_cli.release_claim()
    check("active background Jobscraper-next session defers overlapping headless launch", held_while_desktop_active)
    check("wrong-project UI triggers headless cline-cli attach without focusing Earlier window",
          popen_mock.called and wh_cli.goal_sends == 1 and wh_cli.goal_acknowledged and not fg_calls,
          (popen_mock.called, wh_cli.goal_sends, wh_cli.goal_acknowledged, fg_calls))
    # Windowless autostart succeeds cleanly when headless_attach is enabled
    wh_nowin = MonitorWorker(queue.Queue(), {
        **cfg, "project_name": "Jobscraper-next", "workspace_dir": ws_job, "headless_attach": True,
        "headless_cli_path": fake_cli, "dry_run": True,
    })
    with patch.object(wh_nowin, "_enum_windows", return_value=[]):
        wh_nowin._begin()
    ok_nowin = (wh_nowin.state != wh_nowin.IDLE and wh_nowin.headless_claim is not None)
    wh_nowin.release_claim()
    check("MonitorWorker starts attached headlessly even with zero GUI windows", ok_nowin)

    # 4. Frozen dir mtime + >30s gap with status='running' across TWO external Earlier sessions blocks headless Jobscraper launch
    s_e1 = os.path.join(s_tmp, "session_earlier_1")
    s_e2 = os.path.join(s_tmp, "session_earlier_2")
    s_dead_cli = os.path.join(s_tmp, "session_dead_cli")
    for p_dir in (s_e1, s_e2, s_dead_cli):
        os.makedirs(p_dir, exist_ok=True)
    with open(os.path.join(s_e1, "session_earlier_1.json"), "w", encoding="utf-8") as f:
        _json.dump({"session_id": "s_e1", "cwd": ws_other, "source": "desktop", "status": "running", "pid": 26840}, f)
    with open(os.path.join(s_e1, "session_earlier_1.messages.json"), "w", encoding="utf-8") as f:
        _json.dump({"messages": [{"role": "assistant", "content": [{"type": "text", "text": "thinking"}]}]}, f)
    with open(os.path.join(s_e2, "session_earlier_2.json"), "w", encoding="utf-8") as f:
        _json.dump({"session_id": "s_e2", "cwd": ws_other, "source": "desktop", "status": "running", "pid": 26840}, f)
    with open(os.path.join(s_e2, "session_earlier_2.messages.json"), "w", encoding="utf-8") as f:
        _json.dump({"messages": [{"role": "user", "content": [{"type": "tool_result"}]}]}, f)
    with open(os.path.join(s_dead_cli, "session_dead_cli.json"), "w", encoding="utf-8") as f:
        _json.dump({"session_id": "s_dead", "cwd": ws_other, "source": "cli", "status": "running", "pid": 99999999}, f)
    with open(os.path.join(s_dead_cli, "session_dead_cli.messages.json"), "w", encoding="utf-8") as f:
        _json.dump({"messages": [{"role": "user", "content": []}]}, f)
    os.utime(os.path.join(s_e1, "session_earlier_1.messages.json"), (now_t - 45, now_t - 45))
    os.utime(s_e1, (now_t - 7200, now_t - 7200))  # Frozen Windows dir mtime must NOT hide live messages.json
    os.utime(os.path.join(s_e2, "session_earlier_2.messages.json"), (now_t - 50, now_t - 50))
    with open(other_msg, "w", encoding="utf-8") as f:
        _json.dump({"messages": [{"role": "assistant", "content": [{"type": "text", "text": "done"}]}]}, f)
    os.utime(other_msg, (now_t - 90, now_t - 90))
    os.utime(job_msg, (now_t - 90, now_t - 90))
    with open(os.path.join(s_job_dir, "session_job.json"), "w", encoding="utf-8") as f:
        _json.dump({"session_id": "s_job", "cwd": ws_job, "source": "desktop", "status": "idle"}, f)
    act_two = session_activity_for_workspace(ws_job, sessions_dir=s_tmp, now=now_t, quiet_s=30)
    check("counts 2 running Earlier sessions even >30s gap/frozen dir_mtime and ignores dead CLI pid",
          not act_two["target_busy"] and act_two["other_busy_count"] == 2 and "s_dead" not in act_two["other_sessions"],
          act_two)

    # 5. Headless turn timeout logs time budget cooldown instead of inflating network_retry_count
    class _TimeoutProc:
        def __init__(self):
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO('{"type":"error","message":"run timed out after 900s"}\n')
        def poll(self): return 1
        def wait(self): return 1
    wt = MonitorWorker(queue.Queue(), {**cfg, "project_name": "Jobscraper-next", "workspace_dir": ws_job, "headless_attach": True, "dry_run": False})
    wt.state = wt.MONITORING
    wt.network_retry_count = 0
    with patch("cline_auto_continue.subprocess.Popen", return_value=_TimeoutProc()):
        wt._run_headless_process(fake_cli, ws_job, "hi", "test")
    check("headless turn timeout avoids fake network_retry_count increment",
          wt.network_retry_count == 0 and wt.retry_count == 0 and wt.retry_wait_until > 0)

    # 6. Cached supervisor guidance returns str (never list) when called twice within 45s without tail
    ws_sup = MonitorWorker(queue.Queue(), {**cfg, "workspace_dir": "D:\\Jobscraper-next", "intelligent_supervision": True})
    ws_sup._last_sup_guidance_at = __import__("time").monotonic()
    ws_sup._last_sup_guidance_val = (["GOAL applied=1191 target=10000"], False)
    s_cached, d_cached = ws_sup._collect_supervisor_guidance("")
    check("cached _collect_supervisor_guidance returns string instead of raw list",
          isinstance(s_cached, str) and "[SUPERVISOR] GOAL applied=1191" in s_cached and not d_cached,
          (type(s_cached), s_cached))
    ws_sup._collect_supervisor_guidance("stuck on best_1798227991518_2e1975 MISSING_REQUIRED")
    s_repeat, _ = ws_sup._collect_supervisor_guidance("still retrying best_1798227991518_2e1975")
    check("supervisor ANTI-STALL detects repeated best_* row IDs across headless tails",
          "ANTI-STALL:" in s_repeat and "best_1798227991518_2e1975" in s_repeat and "--park best_1798227991518_2e1975" in s_repeat,
          s_repeat)

    # 7. Active external Earlier session blocks cmdline fallback during blank UIA reload
    wb_iso = MonitorWorker(queue.Queue(), {
        **cfg, "project_name": "Jobscraper-next", "workspace_dir": ws_job,
        "headless_attach": True, "headless_cli_path": fake_cli, "headless_sessions_dir": s_tmp,
    })
    wb_iso.hwnd = 55557
    os.utime(os.path.join(s_e1, "session_earlier_1.messages.json"), (now_t - 5, now_t - 5))
    orig_t, orig_e, orig_c = wb_iso._window_title, cac_mod.process_exe_name, cac_mod._window_process_cmdline
    try:
        wb_iso._window_title = lambda h: "Cline v0.0.52"
        cac_mod.process_exe_name = lambda pid: "cline-app.exe"
        cac_mod._window_process_cmdline = lambda h: '"D:\\Cline\\cline-app.exe" D:\\Jobscraper-next'
        check("active external Earlier session blocks cmdline fallback when UIA workspace missing",
              not wb_iso._workspace_ok(desk_no_ws))
    finally:
        wb_iso._window_title, cac_mod.process_exe_name, cac_mod._window_process_cmdline = orig_t, orig_e, orig_c

    # 8. Dead host HWND cleanly clears window claim and falls back to headless instead of calling snapshot()
    wb_dead = MonitorWorker(queue.Queue(), {
        **cfg, "project_name": "Jobscraper-next", "workspace_dir": ws_job,
        "headless_attach": True, "headless_cli_path": fake_cli, "headless_sessions_dir": s_tmp,
        "dry_run": False, "auto_continue": True, "idle_quiet_s": 1,
    })
    wb_dead.hwnd, wb_dead.state, wb_dead.claim = 55558, wb_dead.MONITORING, object()
    os.utime(job_msg, (now_t - 90, now_t - 90))
    os.utime(other_msg, (now_t - 90, now_t - 90))
    os.utime(os.path.join(s_e1, "session_earlier_1.messages.json"), (now_t - 90, now_t - 90))
    with open(os.path.join(s_e1, "session_earlier_1.json"), "w", encoding="utf-8") as f:
        _json.dump({"session_id": "s_e1", "cwd": ws_other, "source": "desktop", "status": "idle"}, f)
    with open(os.path.join(s_e2, "session_earlier_2.json"), "w", encoding="utf-8") as f:
        _json.dump({"session_id": "s_e2", "cwd": ws_other, "source": "desktop", "status": "idle"}, f)
    snap_calls = []
    with patch.object(cac_mod.user32, "IsWindow", return_value=0), \
         patch.object(wb_dead.ui, "snapshot", side_effect=lambda: snap_calls.append(1)), \
         patch.object(wb_dead, "_tick_headless") as mock_tick:
        wb_dead._scan()
    wb_dead.release_claim()
    check("dead host HWND clears claim cleanly and falls back to headless without UIA snapshot",
          wb_dead.hwnd is None and wb_dead.claim is None and not snap_calls and mock_tick.called)

try:
    os.remove(_TEST_LOG_PATH)
except OSError:
    pass
try:
    os.remove(_TEST_SLOTS_PATH)
except OSError:
    pass


print()
if FAILURES:
    print(f"{len(FAILURES)} test(s) FAILED")
    raise SystemExit(1)
print("all tests passed")

