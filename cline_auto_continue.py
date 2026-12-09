# -*- coding: utf-8 -*-
"""Cline Auto-Resume for Windows — keeps a Cline (VS Code extension) task going.

Modelled on claude-desktop-auto-resume (same "read the interface like a screen
reader" approach, no screenshots, no OCR):

* watches the VS Code window(s) that host the Cline webview,
* reads the webview's accessibility tree every ~20 seconds,
* detects the state a task was left in and acts:

  RESUME     visible "Resume Task" button        -> clicks it (optional)
  APPROVAL   visible "Approve" button            -> clicks Approve (optional)
  API ERROR  "Retry" button after a failed call  -> clicks Retry with backoff (optional)
  LIMIT      rate/usage-limit notice             -> remembers the reset time and sends
                                                   the resume message a minute after it
  IDLE       task finished, nothing pending      -> sends your "continue" message
                                                   after a quiet delay (optional)

* holds still while you are using the mouse or keyboard,
* keeps the PC awake while a resume is armed.

The pure detection helpers (parse_reset_time, detect_limit_notice, read_state,
plan_action) work on Node trees and are unit-tested without UI Automation:

    py test_cline.py

Probe the real interface of any window with tools/probe_cline_ui.py — it prints
the control names the detection code matches, so a Cline UI change is a
two-minute fix instead of a mystery:

    py probe_cline_ui.py list
    py probe_cline_ui.py dump code
"""

import ctypes
import ctypes.wintypes
import datetime as dt
import json
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from tkinter import ttk, messagebox, simpledialog
from resource_monitor import ResourceMonitor
from campaign_budget import CampaignBudget, BudgetBlocked, campaign_key
from supervisor import HeartbeatWriter

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "cline_auto_continue_config.json")
LOG_PATH = os.path.join(BASE_DIR, "cline_auto_continue.log")
CAMPAIGN_PATH = os.path.join(BASE_DIR, "cline_campaign_budget.sqlite")

DEFAULT_CONFIG = {
    "language": "en",
    "scan_interval_s": 20,
    "send_delay_after_reset_s": 60,
    "message": ("You were interrupted. Please continue from where you left off "
                "if possible autonomously."),
    "auto_resume": True,          # click "Resume Task" when a task is resumable
    "auto_approve": False,        # click "Approve" when Cline asks for permission
    "auto_retry": True,           # click "Retry" after an API error
    "api_retry_wait_s": 30,
    "max_retries": 6,
    "max_run_minutes": 360,
    "monitor_chrome": True,
    "resource_interval_s": 30,
    "minimum_free_ram_mib": 1200,
    "max_unknown_limit_minutes": 30,
    "send_ack_timeout_s": 120,
    "freeinference_daily_reset": False,
    "model_fallback_labels": [],
    "auto_model_switch": False,

    "retry_wait_s": 600,
    "auto_continue": False,       # send the message when the task sits idle
    "dry_run": True,             # report every action instead of clicking/typing
    "goal": "",                   # keep the chat working toward this; empty = off
    "goal_done_marker": "GOAL REACHED",  # the agent ends its final message with this
    "goal_max_sends": 30,         # safety cap on continue messages per chat
    "campaign_id": "",           # explicit opt-in durable budget across restarts
    "auto_handover": False,
    "handover_checkpoint_path": "",  # operator-approved sanitized progress file
    "max_handovers": 4,
    "new_session_wait_s": 20,       # start a fresh chat when the context fills up
    "handover_request_text": ("This chat is running out of context window. Write a "
                              "compact HANDOVER for a fresh session: the goal, what "
                              "is done, what is next, files and gotchas. End your "
                              "message with exactly: HANDOVER READY"),
    "handover_continue_text": ("You are continuing work from a previous chat that "
                               "hit its context limit. Its handover:"),
    "handover_max_wait_s": 300,   # how long to wait for the handover to be written
    "idle_quiet_s": 180,          # ...only after this much quiet, so a streaming
                                  # turn is never interrupted mid-flight
    "verify_delay_s": 30,
    "keep_awake": True,
    "start_delay_s": 3,
    "pause_on_user_input": True,
    "foreign_input_quiet_s": 10,
}

# Explicit opt-in; existing installations retain their saved preferences.
LONG_RUN_PRESET = {
    "max_run_minutes": 900, "goal_max_sends": 500,
    "idle_quiet_s": 30, "scan_interval_s": 10,
    "max_handovers": 10, "handover_max_wait_s": 300, "new_session_wait_s": 30,
    "auto_continue": True, "auto_resume": True, "auto_retry": True,
    "auto_approve": False, "dry_run": True, "keep_awake": True,
    "max_retries": 3, "api_retry_wait_s": 30, "send_ack_timeout_s": 120,
    "monitor_chrome": True, "resource_interval_s": 30, "minimum_free_ram_mib": 1400,
    "auto_handover": False, "auto_model_switch": False,
}


def long_run_options(freeinference):
    return {**LONG_RUN_PRESET, "freeinference_daily_reset": bool(freeinference)}


user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# Explicit pointer-sized return types on 64-bit Windows.
for _dll, _name, _restype, _args in (
    (kernel32, "CreateMutexW", ctypes.wintypes.HANDLE, [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]),
    (kernel32, "OpenMutexW", ctypes.wintypes.HANDLE, [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]),
    (kernel32, "CloseHandle", ctypes.wintypes.BOOL, [ctypes.wintypes.HANDLE]),
    (kernel32, "OpenProcess", ctypes.wintypes.HANDLE, [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]),
    (kernel32, "QueryFullProcessImageNameW", ctypes.wintypes.BOOL, [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.wintypes.LPWSTR, ctypes.POINTER(ctypes.wintypes.DWORD)]),
    (user32, "GetClassNameW", ctypes.c_int, [ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR, ctypes.c_int]),
    (kernel32, "ReleaseMutex", ctypes.wintypes.BOOL, [ctypes.wintypes.HANDLE]),
    (kernel32, "GlobalAlloc", ctypes.c_void_p, [ctypes.wintypes.UINT, ctypes.c_size_t]),
    (kernel32, "GlobalLock", ctypes.c_void_p, [ctypes.c_void_p]),
    (kernel32, "GlobalUnlock", ctypes.wintypes.BOOL, [ctypes.c_void_p]),
    (kernel32, "GlobalFree", ctypes.c_void_p, [ctypes.c_void_p]),
    (user32, "SetClipboardData", ctypes.wintypes.HANDLE, [ctypes.wintypes.UINT, ctypes.wintypes.HANDLE]),
    (user32, "GetForegroundWindow", ctypes.wintypes.HWND, []),
    (user32, "SetForegroundWindow", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND]),
    (user32, "IsWindow", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND]),
):
    _fn = getattr(_dll, _name)
    _fn.restype, _fn.argtypes = _restype, _args

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def keep_awake(armed):
    """Stop Windows from sleeping while a resume is armed; allow it otherwise."""
    flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if armed else 0)
    ctypes.windll.kernel32.SetThreadExecutionState(flags)


def set_clipboard_text(text):
    """CF_UNICODETEXT onto the clipboard; True on success. Long messages with
    newlines and UIA-special characters survive a paste, unlike SendKeys."""
    try:
        if not user32.OpenClipboard(0):
            return False
        try:
            user32.EmptyClipboard()
            data = ctypes.create_unicode_buffer(text)
            handle = kernel32.GlobalAlloc(0x0042, ctypes.sizeof(data))
            if not handle:
                return False
            dst = kernel32.GlobalLock(handle)
            if not dst:
                kernel32.GlobalFree(handle)
                return False
            ctypes.memmove(dst, data, ctypes.sizeof(data))
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(13, handle):      # CF_UNICODETEXT
                kernel32.GlobalFree(handle)
                return False
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return False


def process_exe_name(pid):
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        kernel32.CloseHandle(handle)


HOST_EXES = ("code.exe", "code - insiders.exe", "cline-app.exe")


def window_class_name(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)


def render_widgets(hwnd):
    """The child windows that hold the app's web pages ("Chrome_RenderWidgetHostHWND")."""
    found = []

    @WNDENUMPROC
    def visit(child, _lparam):
        name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(child, name, 64)
        if name.value == "Chrome_RenderWidgetHostHWND":
            found.append(child)
        return True
    user32.EnumChildWindows(hwnd, visit, 0)
    return found


def wake_accessibility(win):
    """Chromium builds the accessibility tree only when a client asks for it.
    The render widget is asked first, then every document, or the window's own
    tree may show no page at all."""
    import uiautomation as auto
    try:
        for hwnd in render_widgets(win.NativeWindowHandle):
            try:
                auto.ControlFromHandle(hwnd).GetChildren()
            except Exception:
                pass
    except Exception:
        pass
    try:
        started = time.monotonic()
        for ctrl, _ in auto.WalkControl(win, includeTop=False, maxDepth=80):
            if time.monotonic() - started > 10:
                break
            if ctrl.ControlTypeName == "DocumentControl":
                try:
                    tp = ctrl.GetTextPattern()
                    if tp:
                        tp.DocumentRange.GetText(32)
                except Exception:
                    pass
                try:
                    ctrl.GetChildren()
                except Exception:
                    pass
    except Exception:
        pass


def host_window_label(exe, cls, title, rect):
    """Exclude known desktop helper windows; label real hosts honestly."""
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    if width < 160 or height < 120:
        return None
    if exe == "cline-app.exe":
        if cls.casefold() in {"bot.cline.app-sic", "tao thread event target"}:
            return None
        if cls.casefold() != "tauri window" and not title.strip():
            return None
        return "Cline Desktop" + (" — " + title.strip() if title.strip() else "")
    if exe in ("code.exe", "code - insiders.exe"):
        if not title.strip():
            return None
        return "VS Code — " + title.strip()
    return None


def enum_vscode_windows():
    """[(hwnd, title, (l, t, r, b))] of visible windows that can host a Cline
    webview: VS Code (the extension) and the Cline desktop app itself."""
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def visit(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = process_exe_name(pid.value)
        if exe not in HOST_EXES:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(buf, length + 1)
        rect = ctypes.wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        bounds = (rect.left, rect.top, rect.right, rect.bottom)
        label = host_window_label(exe, window_class_name(hwnd), buf.value, bounds)
        if label:
            found.append((hwnd, label, bounds))
        return True

    user32.EnumWindows(visit, 0)
    return found


def _mutex_name(hwnd):
    return "ClineAutoResume:%d" % hwnd


def claim_named_mutex(name):
    handle = ctypes.windll.kernel32.CreateMutexW(None, True, name)
    if not handle:
        return None
    if ctypes.windll.kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
        ctypes.windll.kernel32.CloseHandle(handle)
        return None
    return handle


def claim_window(hwnd):
    """Take this window for this copy; None when another copy already watches it."""
    return claim_named_mutex(_mutex_name(hwnd))


def release_claim(claim):
    if claim:
        kernel32.ReleaseMutex(claim)
        kernel32.CloseHandle(claim)


def claimed(hwnd):
    handle = ctypes.windll.kernel32.OpenMutexW(0x00100000, False, _mutex_name(hwnd))
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return False


# --- the accessibility tree as plain nodes ------------------------------------

@dataclass(eq=False)
class Node:
    name: str
    type: str
    rect: tuple = (0, 0, 0, 0)
    control: object = None
    parent: object = None
    children: list = field(default_factory=list)
    role: str = ""

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def ancestors(self):
        node = self.parent
        while node:
            yield node
            node = node.parent

    def inside(self, name):
        return any(n.name.casefold() == name for n in self.ancestors())

    @property
    def visible(self):
        l, t, r, b = self.rect
        return r > l and b > t


def content_hidden(root):
    """True when every web document in the window is empty and has no size —
    Chromium hides the page of a covered or minimized window."""
    documents = [n for n in root.walk() if n.type == "DocumentControl"]
    return bool(documents) and all(not n.visible and not n.children for n in documents)


class InputGuard:
    """Is anyone else using the mouse or keyboard right now?

    GetLastInputInfo cannot tell whose input it was, and our own SendKeys counts
    as input too — so while the tool is sending it does not count the input as
    foreign (and a user taking over mid-send pauses the next chunk).
    """

    def __init__(self, quiet_s=10):
        self.quiet_s = quiet_s
        self.sending_until = 0.0

    def _last_input_age(self):
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.wintypes.UINT),
                        ("dwTime", ctypes.wintypes.DWORD)]
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return 1e9
        tick = ctypes.windll.kernel32.GetTickCount()
        age_ms = (tick - info.dwTime) & 0xFFFFFFFF        # tick wraps every 49 days
        return age_ms / 1000.0

    def user_busy(self):
        if time.monotonic() < self.sending_until:
            return False
        return self._last_input_age() < self.quiet_s

    def mark_own_input(self, hold_s=3.0):
        self.sending_until = time.monotonic() + hold_s




# --- detection: what state is the Cline webview in? ---------------------------
# All of this works on Node trees and never touches UI Automation, so the tests
# feed it fake trees built the same way the reader builds real ones.

# The chat input, by its placeholder. Cline has changed this wording several
# times ("Type a task...", "What can I build for you?", ...); the probe tool
# prints the real one when it does not match any more.
PROMPT_PLACEHOLDERS = re.compile(
    r"^(type a (task|message)|ask.*anything|what can i (build|help).*|"
    r"implement.*|describe.*|enter your task.*)", re.I)

# Buttons by lowercase name. "Reject" and "Deny" are deliberately never clicked;
# they are matched only so an Approve/Reject pair is recognised as a real prompt.
APPROVE_NAMES = {"approve", "approve changes", "save changes", "save & approve"}
REJECT_NAMES = {"reject", "reject changes", "deny", "deny permission"}
RETRY_NAMES = {"retry", "try again"}
RESUME_NAMES = {"resume task", "resume"}
STOP_NAMES = {"stop", "cancel", "pause", "stop task"}
LIMIT_PHRASES = re.compile(
    r"(rate limit(?:ing)? (?:is )?(?:active|reached)|usage limit (?:reached|exceeded)|"
    r"(?:reached|hit|exceeded) (?:your |the )?(?:usage|daily|free|weekly) limit|"
    r"credit balance is too low|insufficient (?:credits|balance)|"
    r"(?:daily cost quota|daily quota|quota) (?:exceeded|exhausted)|daily_quota_exceeded|429\s*[:\-]?\s*too many requests)", re.I)

# Context-full signals. Cline shows no context meter through UIA, so the
# trigger is the wording the app and the API produce when the window is full.
CONTEXT_PHRASES = re.compile(
    r"(?:context (?:window|length|limit)[^\n]{0,40}(?:full|exhaust|exceed|overflow)|"
    r"(?:exceed(?:s|ed)?|beyond)[^\n]{0,35}(?:context window|maximum context)|"
    r"prompt (?:is )?too long|context_length_exceeded|"
    r"(?:input|prompt) tokens?[^\n]{0,50}(?:exceed|too many)|"
    r"(?:request|conversation)[^\n]{0,25}exceeds[^\n]{0,30}context|"
    r"context low)", re.I)
HANDOVER_READY = "handover ready"


def parse_reset_time(text, now=None):
    """A reset time in the notice text as a naive local datetime, or None.

    Understands: 'Resets at 2:40 PM', 'resets 14:40', 'resets Mon 6:00 PM',
    'try again in 4:30', 'in 2 hr 15 min', 'in 45 seconds'.
    """
    if not text:
        return None
    now = now or dt.datetime.now()
    text = text.replace("\u2019", "'")

    def clock(match):
        h, m = int(match["h"]), int(match["m"] or 0)
        if "p" in (match["ap"] or "").casefold() and h != 12:
            h += 12
        if "a" in (match["ap"] or "").casefold() and h == 12:
            h = 0
        return dt.time(h % 24, m)

    m = re.search(r"\bin\s+(?P<h>\d{1,2}):(?P<m>[0-5][0-9])\b", text, re.I)
    if m:                       # countdown "try again in 4:30" = 4 min 30 s
        return now + dt.timedelta(minutes=int(m["h"]), seconds=int(m["m"]))

    m = re.search(r"\b(?:in|after|for the next)\s+(?P<h>\d+)\s*h(?:r|our)?s?"
                  r"(?:\s*(?P<m>\d+)\s*m(?:in)?)?", text, re.I)
    if m:                                            # "in 2 hr 15 min" — the 'h' is required
        return now + dt.timedelta(hours=int(m["h"]), minutes=int(m["m"] or 0))

    m = re.search(r"\b(?:in|after|for the next)\s+(?P<m>\d+)\s*min", text, re.I)
    if m:
        return now + dt.timedelta(minutes=int(m["m"]))

    m = re.search(r"\b(?:in|after|for the next)\s+(?P<s>\d+)\s*sec", text, re.I)
    if m:
        return now + dt.timedelta(seconds=int(m["s"]))

    m = re.search(r"\b(?P<h>[01]?[0-9]|2[0-3]):(?P<m>[0-5][0-9])\s*(?P<ap>[ap]\.?m\.?)?\b", text, re.I)
    if m and (m["ap"] or int(m["h"]) <= 23):
        t = clock(m)
        candidate = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if candidate < now - dt.timedelta(minutes=10):
            candidate += dt.timedelta(days=1)          # stale same-day time
        return candidate

    weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    for index, day in enumerate(weekdays):
        if re.search(r"\b%s\b" % day[:3], text, re.I):
            m = re.search(r"(?P<h>1?[0-9])(?::(?P<m>[0-5][0-9]))?\s*(?P<ap>[ap]\.?m\.?)?", text, re.I)
            if m:
                t = clock(m)
                days = (index - now.weekday()) % 7
                candidate = (now + dt.timedelta(days=days)).replace(
                    hour=t.hour, minute=t.minute, second=0, microsecond=0)
                if candidate < now:
                    candidate += dt.timedelta(days=7)
                return candidate
    return None


def detect_limit_notice(texts, now=None):
    """(phrase, reset) when one of the texts is a limit notice; (None, None) otherwise.
    Usage forecasts and ordinary mentions of the word 'limit' do not trigger."""
    for text in texts:
        match = LIMIT_PHRASES.search(text)
        if match:
            return text.strip(), parse_reset_time(text, now=now)
    return None, None


def find_prompt(nodes):
    """The chat input. The Cline desktop app exposes its composer as a wide
    ComboBoxControl near the bottom ("Type a task…", "…submit to queue another
    message"); VS Code's extension uses a plain textarea. Order of attempts:
    an EditControl whose placeholder matches, then the bottom-most wide combo
    box, then the bottom-most wide EditControl (the composer is always the
    lowest text box in the webview)."""
    named = [n for n in nodes if n.type == "EditControl" and n.visible
             and PROMPT_PLACEHOLDERS.match(n.name.strip())]
    if named:
        return named[0]
    combos = [n for n in nodes if n.type == "ComboBoxControl" and n.visible
              and (n.rect[2] - n.rect[0]) > 300]
    if combos:
        return max(combos, key=lambda n: n.rect[3])
    boxes = [n for n in nodes if n.type == "EditControl" and n.visible
             and (n.rect[2] - n.rect[0]) > 200]
    if not boxes:
        return None
    return max(boxes, key=lambda n: n.rect[3])


def button_by_names(nodes, names):
    for n in nodes:
        if n.type == "ButtonControl" and n.visible and n.name.strip().casefold() in names:
            return n
    return None


@dataclass(eq=False)
class WebviewState:
    """What one scan of the Cline webview found."""
    prompt: object = None
    approve: object = None
    retry: object = None
    resume: object = None
    busy: bool = False
    limit_phrase: str = None
    limit_reset: object = None
    context_phrase: str = None
    auth_error: bool = False
    goal_done: bool = False
    handover_ready: bool = False
    texts: list = field(default_factory=list)


def read_state(root, goal_marker=None):
    """Scan a webview document (or a whole window) into a WebviewState.
    goal_marker: the goal-completion marker to look for in the transcript."""
    nodes = [n for n in root.walk()]
    texts = [n.name.strip() for n in nodes if n.type in ("TextControl", "DocumentControl")
             and n.name.strip()]
    phrase, reset = detect_limit_notice(texts)
    ctx = next((t for t in texts if CONTEXT_PHRASES.search(t)), None)
    joined = "\n".join(texts)
    goal_done = exact_marker(joined, goal_marker)
    stop = button_by_names(nodes, STOP_NAMES)
    if stop is None:
        # The desktop app names it "Stop agent" while a turn is running.
        stop = next((n for n in nodes if n.type == "ButtonControl" and n.visible
                     and n.name.strip().casefold().startswith("stop ")), None)
    running = any(n.type == "StatusBarControl" and n.name.strip().casefold() == "running"
                  for n in nodes)
    reject = button_by_names(nodes, REJECT_NAMES)
    approve = button_by_names(nodes, APPROVE_NAMES)
    # An Approve is only an approval prompt when a Reject sits beside it — the
    # word "approve" also appears in settings prose ("Auto-approve"), never as a
    # button next to "Reject".
    if approve and not reject:
        approve = None
    state = WebviewState(
        prompt=find_prompt(nodes),
        approve=approve,
        retry=button_by_names(nodes, RETRY_NAMES),
        resume=button_by_names(nodes, RESUME_NAMES),
        busy=bool(stop) or running,
        limit_phrase=phrase,
        limit_reset=reset,
        context_phrase=ctx,
        goal_done=goal_done,
        handover_ready=exact_marker(joined, HANDOVER_READY),
        texts=texts)
    return state


def exact_marker(text, marker):
    lines = (text or "").strip().splitlines()
    return bool(marker and lines and lines[-1].strip().casefold() == marker.strip().casefold())


def unique_named(nodes, label, kinds):
    matches = [n for n in nodes if n.visible and n.type in kinds and n.name.strip() == label]
    return matches[0] if len(matches) == 1 else None


def next_model(labels, current):
    if not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels):
        return None
    if len(labels) != len(set(labels)) or current not in labels:
        return None
    index = labels.index(current) + 1
    return labels[index] if index < len(labels) else None


def goal_decision(goal, goal_done, sends, max_sends):
    """Pure goal-state machine: 'stop_done' | 'stop_cap' | 'continue'."""
    if goal and goal_done:
        return "stop_done"
    if sends >= max_sends:
        return "stop_cap"
    return "continue"


def refine_state(state, tail, goal_marker=None):
    """Scope the transcript signals (limit, context, goal, handover) to the last
    assistant message. The full transcript keeps quoting earlier turns — this
    conversation itself triggered 'GOAL REACHED' from a test string quoted two
    hours earlier, so whole-transcript matching is unusable."""
    if not tail:
        state.goal_done = state.handover_ready = False
        # A historical transcript alone cannot justify opening a new chat.
        # Current error evidence is supplied separately by the live scanner.
        state.context_phrase = None
        return state
    phrase, reset = detect_limit_notice([tail])
    state.limit_phrase, state.limit_reset = phrase, reset
    match = CONTEXT_PHRASES.search(tail)
    state.context_phrase = match.group(0) if match else None
    state.goal_done = exact_marker(tail, goal_marker)
    state.handover_ready = exact_marker(tail, HANDOVER_READY)
    return state


def decide_action(state, cfg, now=None):
    """The pure decision: what should the tool do about this state right now?

    Returns (action, target) with action one of:
      'approve' 'resume' 'retry' 'wait_limit' 'send' 'observe'
    Priority order, and why:
      resume  — an interrupted task is the strongest signal; clicking it costs
                nothing and changes nothing else.
      approve — while approval is pending nothing else can proceed, and the
                model is mid-task (not idle), so idle-continue must not fire.
      retry   — an API error left a Retry button; back off first via wait_s.
      wait_limit — a limit notice; the reset time decides when we come back.
      send    — the task sits idle with nothing pending; offer to continue.
      observe — everything else (including a busy turn: never interrupt it).
    """
    now = now or dt.datetime.now()
    if state.busy:
        return ("observe", None)
    if state.limit_phrase:
        return ("wait_limit", state.limit_reset)
    if state.resume is not None:
        return ("resume", state.resume) if cfg.get("auto_resume") else ("observe", None)
    if state.approve is not None:
        return ("approve", state.approve) if cfg.get("auto_approve") else ("observe", None)
    if state.retry is not None:
        return ("retry", state.retry) if cfg.get("auto_retry") else ("observe", None)
    if state.limit_phrase:
        return ("wait_limit", state.limit_reset)
    if (state.busy or state.prompt is None):
        return ("observe", None)
    if cfg.get("auto_continue"):
        return ("send", state.prompt)
    return ("observe", None)



# --- the UI layer: reading and acting on the real window ----------------------

def read_uia_tree(win):
    """A window's accessibility tree as Nodes, read once. Shared by the worker
    and the probe tool."""
    import uiautomation as auto
    root = Node("window", "WindowControl", control=win)
    stack = [(-1, root)]
    started = time.monotonic()
    try:
        for i, (ctrl, depth) in enumerate(auto.WalkControl(win, includeTop=False, maxDepth=130)):
            if i > 30000 or time.monotonic() - started > 15:
                raise RuntimeError("Accessibility scan incomplete; no action taken")
            try:
                r = ctrl.BoundingRectangle
                node = Node(ctrl.Name or "", ctrl.ControlTypeName,
                            (r.left, r.top, r.right, r.bottom), ctrl,
                            role=ctrl.AriaRole or "")
            except Exception:
                raise RuntimeError("Accessibility scan incomplete; no action taken")
            while stack[-1][0] >= depth:
                stack.pop()
            node.parent = stack[-1][1]
            node.parent.children.append(node)
            stack.append((depth, node))
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError("Accessibility tree changed; retry on next scan")
    if not any(n.type == "DocumentControl" for n in root.walk()):
        raise RuntimeError("Accessibility scan incomplete; no action taken")
    return root


class BeforeWriteDeferred(RuntimeError):
    """No text or Enter was attempted; a bounded retry is safe."""


def focused_composer_control(composer, focused):
    """Accept the composer itself or its focused editable child, never a sibling."""
    try:
        target = tuple(composer.GetRuntimeId() or ())
        if not target or focused is None or not focused.HasKeyboardFocus:
            return None
        current = focused
        for depth in range(16):
            if current is None:
                return None
            identity = tuple(current.GetRuntimeId() or ())
            if identity == target:
                return focused if depth == 0 or focused.ControlTypeName == "EditControl" else None
            current = current.GetParentControl()
    except Exception:
        return None
    return None


class ClineUI:
    """Reads the VS Code window's accessibility tree into Nodes and acts on them.
    All calls happen on the worker thread (its own COM apartment)."""

    def __init__(self, worker):
        self.worker = worker
        self.clicks = 0

    def snapshot(self):
        """Read the best available host window: the claimed one first, then the
        others — helper windows of the Cline desktop app expose no page at all,
        so the scan falls through to the live one."""
        import uiautomation as auto
        candidates = []
        if self.worker.hwnd:
            candidates.append(self.worker.hwnd)
        if not candidates:
            raise RuntimeError("Select and claim a Cline window first")
        last = None
        for look in range(2):
            for hwnd in candidates:
                try:
                    win = auto.ControlFromHandle(hwnd)
                except Exception:
                    continue
                wake_accessibility(win)
                try:
                    root = read_uia_tree(win)
                except RuntimeError as exc:
                    last = exc
                    continue
                if not content_hidden(root):
                    self._adopt_window(hwnd)
                    return root
                last = RuntimeError("The host window is covered or minimized")
            if look == 0:
                time.sleep(0.7)         # Chromium may still be building the page
        raise last or RuntimeError("No host window could be read")

    def _adopt_window(self, hwnd):
        """Follow the window that actually holds the webview (claim included)."""
        if hwnd == self.worker.hwnd:
            return
        raise RuntimeError("Window changed; explicit selection required")

    def switch_model(self, labels):
        """Experimental exact-label fallback; no global credentials or settings edits."""
        if self.worker.cfg.get("dry_run"):
            self.worker.log("DRY-RUN: model fallback considered; no picker touched")
            return False
        doc = self.webview_root(self.snapshot())
        if doc is None or read_state(doc).busy or not isinstance(labels, list):
            return False
        kinds = ("ButtonControl", "ComboBoxControl")
        nodes = list(doc.walk())
        current = [(label, unique_named(nodes, label, kinds)) for label in labels]
        current = [(label, control) for label, control in current if control is not None]
        if len(current) != 1:
            return False
        label, picker = current[0]
        target = next_model(labels, label)
        if target is None:
            return False
        self.click(picker)
        time.sleep(0.5)
        doc = self.webview_root(self.snapshot())
        if doc is None or read_state(doc).busy:
            return False
        option = unique_named(doc.walk(), target, ("ListItemControl", "MenuItemControl", "RadioButtonControl"))
        if option is None:
            return False
        self.click(option)
        time.sleep(0.5)
        doc = self.webview_root(self.snapshot())
        if doc is None:
            return False
        nodes = list(doc.walk())
        return (unique_named(nodes, target, kinds) is not None and
                unique_named(nodes, label, kinds) is None)

    def _read(self, win):
        return read_uia_tree(win)

    def webview_root(self, root):
        """The document that looks like the Cline webview: it has an Approve/
        Retry/Resume button or the composer. Falls back to the largest document."""
        documents = [n for n in root.walk() if n.type == "DocumentControl" and n.visible]
        matches = []
        for doc in documents:
            recognized = any(n.type in ("EditControl", "ComboBoxControl") and n.visible and
                             (PROMPT_PLACEHOLDERS.match(n.name.strip()) or
                              "submit to queue another message" in n.name.casefold() or
                              "enter your question or type" in n.name.casefold()) for n in doc.walk())
            if recognized or doc.name.strip().casefold() == "cline":
                matches.append(doc)
        return matches[0] if len(matches) == 1 else None


    def click(self, node):
        if self.worker.cfg.get("dry_run"):
            if not node.visible:
                raise RuntimeError("Control is unavailable")
            self.clicks += 1
            self.worker.log("DRY-RUN: would click %r (clicked nothing)"
                            % node.name.strip()[:60])
            return True
        import uiautomation as auto
        if (not self.worker.claim or self.worker.state != self.worker.MONITORING or
                self.worker._stop_event.is_set() or not self.worker.cmds.empty() or
                (self.worker.run_deadline is not None and time.monotonic() >= self.worker.run_deadline)):
            raise RuntimeError("No active claim, pending command or deadline; action deferred")
        if self.worker.guard.user_busy():
            raise RuntimeError("Someone is using the mouse; action deferred")
        self.worker._focus_window(self.worker.hwnd)
        if user32.GetForegroundWindow() != self.worker.hwnd:
            raise RuntimeError("Selected Cline host is not foreground")
        if not node.visible or not node.control.IsEnabled or node.control.IsOffscreen:
            raise RuntimeError("Control is unavailable")
        # Recheck after potentially blocking UIA property reads.
        self._check_send_allowed()
        if user32.GetForegroundWindow() != self.worker.hwnd:
            raise BeforeWriteDeferred("Selected host lost foreground")
        self.clicks += 1
        self.worker.guard.mark_own_input()
        node.control.Click(simulateMove=False)

    def _focused_editor(self, prompt):
        import uiautomation as auto
        if user32.GetForegroundWindow() != self.worker.hwnd:
            return None
        return focused_composer_control(prompt.control, auto.GetFocusedControl())

    def _check_send_allowed(self):
        w = self.worker
        if (not w.claim or w.state != w.MONITORING or w._stop_event.is_set() or
                not w.cmds.empty() or (w.run_deadline is not None and time.monotonic() >= w.run_deadline)):
            raise BeforeWriteDeferred("Watcher stopped or command pending")

    def send(self, prompt, text):
        """Focus a verified composer or its editable child; never replay uncertain writes."""
        if self.worker.cfg.get("dry_run"):
            self.clicks += 1
            self.worker.log("DRY-RUN: would type %d characters into the composer and press "
                            "Enter (typed nothing)" % len(text))
            return True
        import uiautomation as auto
        self._check_send_allowed()
        if self.worker.guard.user_busy():
            raise BeforeWriteDeferred("User input active")
        if self._value(prompt) not in ("", None):
            raise RuntimeError("Composer has an existing draft")
        try:
            self.worker._focus_window(self.worker.hwnd)
            self.click(prompt)
        except RuntimeError as exc:
            raise BeforeWriteDeferred(str(exc)) from exc
        # WebView2 can focus a child EditControl rather than its ComboBox wrapper.
        # Poll briefly, then try UIA SetFocus once; never send to an unrelated element.
        editor = None
        for attempt in range(2):
            if attempt:
                self._check_send_allowed()
                if user32.GetForegroundWindow() != self.worker.hwnd:
                    break
                try:
                    prompt.control.SetFocus()
                except Exception:
                    pass
            for _ in range(6):
                self._check_send_allowed()
                try:
                    editor = self._focused_editor(prompt)
                except Exception:
                    editor = None
                if editor is not None:
                    break
                time.sleep(0.15)
            if editor is not None:
                break
        if editor is None:
            raise BeforeWriteDeferred("Composer focus not verified; no text written")
        from types import SimpleNamespace
        field = SimpleNamespace(control=editor)
        if self._value(field) != "" or self._value(prompt) not in ("", None):
            raise RuntimeError("Composer contains a draft or value is unreadable")
        self._check_send_allowed()
        current = self._focused_editor(prompt)
        if current is None or tuple(current.GetRuntimeId()) != tuple(editor.GetRuntimeId()):
            raise BeforeWriteDeferred("Focus changed before text write")
        # From here on any failure is uncertain: do not auto-retry or erase a draft.
        wrote_value = False
        try:
            pattern = editor.GetValuePattern()
            writable = pattern is not None and not pattern.IsReadOnly
        except Exception:
            writable = False
        self._check_send_allowed()
        if writable:
            try:
                pattern.SetValue(text)
                wrote_value = True
                self.worker.guard.mark_own_input()
            except Exception as exc:
                raise RuntimeError("Text write outcome uncertain; inspect the draft") from exc
        if not wrote_value:
            if not set_clipboard_text(text):
                raise RuntimeError("Could not paste the message")
            self._check_send_allowed()
            self.worker.guard.mark_own_input()
            auto.SendKeys("^v", interval=0.01, waitTime=0.05)
        if self._value(field) != text.strip():
            raise RuntimeError("Composer holds a different draft; not pressing Enter")
        w = self.worker
        current = self._focused_editor(prompt)
        if (w._stop_event.is_set() or not w.cmds.empty() or not w.claim or
                (w.run_deadline is not None and time.monotonic() >= w.run_deadline) or
                current is None or tuple(current.GetRuntimeId()) != tuple(editor.GetRuntimeId())):
            raise RuntimeError("Composer focus or ownership changed; draft left unsent")
        if w._stop_event.is_set() or not w.cmds.empty():
            raise RuntimeError("Stop requested; draft left unsent")
        w.guard.mark_own_input()
        auto.SendKeys("{Enter}", waitTime=0.2)

    @staticmethod
    def _value(node):
        try:
            return node.control.GetValuePattern().Value.strip()
        except Exception:
            try:
                return node.control.GetTextPattern().DocumentRange.GetText(-1).strip()
            except Exception:
                return None


def state_texts(node):
    return [n.name.strip() for n in node.walk()
            if n.type in ("TextControl", "DocumentControl") and n.name.strip()]


def assistant_anchors(doc):
    return [n for n in doc.walk() if n.type == "ButtonControl" and
            n.name.strip().casefold().startswith("copy assistant message")]


def current_error_texts(doc, state):
    """Read accessible alerts and the current retry container, not the whole chat."""
    sources = [n.name for n in doc.walk() if n.visible and
               (n.type == "AlertControl" or n.role.casefold() == "alert")]
    if state.retry is not None and state.retry.parent is not None and state.retry.parent is not doc:
        sources.extend(state_texts(state.retry.parent))
    return sources


def current_context_error(doc, state):
    return next((m.group(0) for text in current_error_texts(doc, state)
                 if (m := CONTEXT_PHRASES.search(text))), None)


AUTH_ERROR = re.compile(r"(?:\b401\b.{0,25}unauthorized|\b403\b.{0,25}forbidden|invalid (?:api )?key|authentication failed|invalid_api_key)", re.I)


def apply_current_errors(doc, state):
    sources = current_error_texts(doc, state)
    state.context_phrase = current_context_error(doc, state) or state.context_phrase
    phrase, reset = detect_limit_notice(sources)
    if phrase:
        state.limit_phrase, state.limit_reset = phrase, reset
    state.auth_error = any(AUTH_ERROR.search(text) for text in sources)
    return state


def fresh_session_candidate(doc, state, draft):
    """Conservative UI evidence: no prior turns, no pending action, empty composer."""
    return bool(doc is not None and state.prompt is not None and draft == "" and
                not assistant_anchors(doc) and not any(n.type == "ButtonControl" and
                    n.name.strip().casefold().startswith(("copy user message", "edit user message"))
                    for n in doc.walk()) and not (state.busy or state.approve or
                    state.retry or state.resume or state.limit_phrase or state.context_phrase or state.auth_error))


def read_checkpoint(path):
    """Explicit operator-selected UTF-8 text; never search for private data."""
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            data = f.read(24001)
        if len(data) > 24000:
            return ""
        text = data.decode("utf-8-sig").strip()
        return text if text and "\x00" not in text else ""
    except (OSError, UnicodeError):
        return ""


def last_assistant_text(doc, prompt):
    """The newest assistant message's text: transcript controls between the last
    'Copy assistant message' button and the composer."""
    copies = assistant_anchors(doc)
    if not copies:
        return ""
    anchor = max(copies, key=lambda n: n.rect[1])
    bottom = prompt.rect[1] if prompt is not None else 10 ** 6
    parts = [n.name.strip() for n in doc.walk()
             if n.type == "TextControl" and n.name.strip()
             and anchor.rect[1] < n.rect[1] < bottom]
    deduped = []
    for part in parts:
        if not deduped or deduped[-1] != part:
            deduped.append(part)
    return "\n".join(deduped)[-12000:]



# --- the worker ----------------------------------------------------------------

class MonitorWorker(threading.Thread):
    """All UI Automation calls happen in this thread (its own COM apartment)."""

    IDLE, STARTING, MONITORING = "IDLE", "STARTING", "MONITORING"

    def __init__(self, out_queue, cfg):
        super().__init__(daemon=True)
        self.out = out_queue
        self.cmds = queue.Queue()
        self.cfg = dict(cfg)
        self.state = self.IDLE
        self.hwnd = None
        self.claim = None
        self.start_deadline = None
        self.guard = InputGuard(self.cfg.get("foreign_input_quiet_s", 10))
        self.ui = ClineUI(self)
        self._stop_event = threading.Event()
        # scheduling state for the watched window
        self.reset_at = None
        self.limit_seen_at = None
        self.idle_since = None
        self.retry_count = 0
        self.retry_wait_until = 0.0
        self.next_scan = 0.0
        self.goal_sends = 0
        self.goal_sent = False
        self.handover_active = False
        self.handover_attempts = 0
        self.handover_count = 0
        self.run_deadline = None
        self.pending_send = False
        self.pending_tail = ""
        self.pending_since = None
        self.goal_acknowledged = False
        self.focus_deferrals = 0
        self.focus_retry_at = 0.0
        self.focus_paused = False
        self.ack_warned = False
        self.scan_missing_since = None
        self.log_path = LOG_PATH
        self.last_heartbeat = time.monotonic()
        self.watchdog_latched = False
        self.campaign = None
        self.campaign_claim = None
        self.campaign_pending = False

    # --- API for the UI thread ---
    def command(self, name, payload=None):
        self.cmds.put((name, payload))

    def shutdown(self):
        self._stop_event.set()

    def heartbeat(self):
        self.last_heartbeat = time.monotonic()

    def check_heartbeat(self, now=None, timeout=60):
        """Called outside the COM worker; a stalled call must not later send stale input."""
        now = time.monotonic() if now is None else now
        if self.watchdog_latched:
            return True
        if self.state not in (self.STARTING, self.MONITORING) or now - self.last_heartbeat < timeout:
            return False
        self.watchdog_latched = True
        self._stop_event.set()
        self.log("UI Automation worker heartbeat stalled; actions disabled. Inspect the chat before reopening the watcher.", "warn")
        return True

    def emit(self, kind, data=None):
        self.out.put((kind, data))

    def log(self, message, level="info"):
        stamp = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}"
        self.emit("log", (f"[{stamp}] {message}", level))
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(f"[{stamp}] {message}\n")
        except OSError:
            pass

    def _enum_windows(self):
        return enum_vscode_windows()

    def _pick_window(self, wins):
        free = [hwnd for hwnd, _, _ in wins if not claimed(hwnd)]
        return free[0] if free else None

    def _get_window(self):
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return None
        import uiautomation as auto
        try:
            return auto.ControlFromHandle(self.hwnd)
        except Exception:
            return None

    def _focus_window(self, hwnd):
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.2)

    def _stop_watching(self):
        self.state = self.IDLE
        self.start_deadline = None
        self.reset_at = self.limit_seen_at = self.idle_since = None
        self.retry_count = 0
        self.release_claim()
        keep_awake(False)
        self.emit("status", dict(action="stopped", busy=False, limit=None, reset=None))

    def _process_commands(self):
        while True:
            try:
                name, payload = self.cmds.get_nowait()
            except queue.Empty:
                return
            if name == "refresh_windows":
                wins = self._enum_windows()
                if self.hwnd and self.hwnd not in {h for h, _, _ in wins}:
                    self._stop_watching()
                    self.hwnd = None
                self.emit("windows", [(h, t) for h, t, _ in wins])
            elif name == "select_window":
                if self.state != self.IDLE:
                    self._stop_watching()
                self.hwnd = payload
            elif name == "start":
                self._begin()
            elif name == "stop":
                self._stop_watching()
                self.log("Stopped watching.")
            elif name == "config":
                if self.state != self.IDLE and (self.cfg.get("campaign_id") or payload.get("campaign_id")) and (payload.get("campaign_id", self.cfg["campaign_id"]) != self.cfg["campaign_id"] or payload.get("dry_run", self.cfg["dry_run"]) != self.cfg["dry_run"]):
                    self._stop_watching()
                    self.log("Campaign/dry-run change stopped the watcher; restart explicitly.", "warn")
                self.cfg.update(payload)
                self.guard.quiet_s = self.cfg.get("foreign_input_quiet_s", 10)
                self.next_scan = 0.0
            elif name == "send_now":
                self._send_now()

    def _begin(self):
        if self._stop_event.is_set() or self.state != self.IDLE:
            return
        if not self.hwnd:
            wins = self._enum_windows()
            if wins:
                self.hwnd = self._pick_window(wins)
                self.emit("windows", [(h, t) for h, t, _ in wins])
        if not self.hwnd:
            self.log("No Cline window found; open one with the Cline panel first.", "warn")
            return
        if not self.claim and not self._claim():
            self.log("Another copy of this tool is already watching that window.", "warn")
            return
        self.goal_sends = 0
        self.goal_sent = False
        self.handover_active = False
        self.handover_attempts = 0
        self.handover_count = 0
        self.retry_count = 0
        self.retry_wait_until = 0
        self.pending_send = False
        self.pending_tail = ""
        self.pending_since = None
        self.goal_acknowledged = False
        self.focus_deferrals = 0
        self.focus_retry_at = 0.0
        self.focus_paused = False
        self.ack_warned = False
        self.scan_missing_since = None
        self.next_scan = 0.0
        self.idle_since = self.reset_at = self.limit_seen_at = None
        self.run_deadline = time.monotonic() + 60 * self.cfg.get("max_run_minutes", 360)
        campaign_id = self.cfg.get("campaign_id", "").strip()
        if campaign_id and not self.cfg.get("dry_run"):
            try:
                self.campaign_claim = claim_named_mutex("ClineAutoResumeCampaign:" + campaign_key(campaign_id))
                if not self.campaign_claim:
                    raise BudgetBlocked("Campaign already held by another watcher")
                self.campaign = CampaignBudget(CAMPAIGN_PATH, campaign_id)
                saved = self.campaign.begin(self.cfg["max_run_minutes"], self.cfg["goal_max_sends"], self.cfg["max_handovers"])
                self.goal_sends = saved["sends"]
                self.goal_sent = self.goal_sends > 0
                self.handover_count = saved["handovers"]
                self.run_deadline = min(self.run_deadline, time.monotonic() + max(0, saved["deadline"] - time.time()))
                self.log("Durable campaign: %d sends used; %d seconds remaining." % (self.goal_sends, max(0, int(self.run_deadline-time.monotonic()))))
            except Exception as exc:
                self.log("Campaign start blocked: %s" % (str(exc) if isinstance(exc, BudgetBlocked) else type(exc).__name__), "warn")
                self._stop_watching()
                return
        self.log("Run settings: %d min, idle %ds, scan %ds, max %d sends; dry run %s." % (
            self.cfg["max_run_minutes"], self.cfg["idle_quiet_s"], self.cfg["scan_interval_s"],
            self.cfg["goal_max_sends"], "ON" if self.cfg["dry_run"] else "OFF"))
        if self.cfg.get("keep_awake", True):
            keep_awake(True)
        delay = self.cfg.get("start_delay_s", 0)
        if delay <= 0:
            self.state = self.MONITORING
            self.log(f"Watching the selected Cline host (hwnd={self.hwnd}).")
        else:
            self.state = self.STARTING
            self.start_deadline = time.monotonic() + delay
            self.log(f"Autonomous control in {delay} s — let go of the mouse.")

    def _claim(self):
        self.release_claim()
        claim = claim_window(self.hwnd)
        if not claim:
            return False
        self.claim = claim
        return True

    def release_claim(self):
        release_claim(self.claim)
        self.claim = None
        release_claim(self.campaign_claim)
        self.campaign_claim = None
        self.campaign = None
        self.campaign_pending = False

    def _reserve_campaign_send(self):
        if self.campaign is not None:
            self.goal_sends = self.campaign.reserve()
            self.campaign_pending = True

    def _settle_campaign_send(self, no_write=False):
        if self.campaign is not None and self.campaign_pending:
            self.goal_sends = self.campaign.settle(no_write=no_write)
            self.campaign_pending = False

    def run(self):
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():
            auto.SetGlobalSearchTimeout(3)
            while not self._stop_event.is_set():
                self.heartbeat()
                try:
                    self._process_commands()
                    self._tick()
                    self.heartbeat()
                except Exception as exc:
                    self.log(f"Monitor error: {exc!r}", "bad")
                    time.sleep(2)
                time.sleep(0.5)
        self.release_claim()
        keep_awake(False)


    def _tick(self):
        if self.state == self.STARTING and time.monotonic() >= self.start_deadline:
            self.state = self.MONITORING
            self.log(f"Watching the selected Cline host (hwnd={self.hwnd}).")
        if self.state != self.MONITORING or self.hwnd is None:
            return
        if self.run_deadline is not None and time.monotonic() >= self.run_deadline:
            self.log("Watch deadline reached; stopping without interrupting Cline.", "warn")
            self._stop_watching()
            return
        if time.monotonic() < self.next_scan:
            return
        self.next_scan = time.monotonic() + self.cfg.get("scan_interval_s", 20)
        self._scan()

    def _scan(self):
        """One read-decide-act pass over the watched window."""
        try:
            root = self.ui.snapshot()
            doc = self.ui.webview_root(root)
        except Exception:
            doc = None
        if doc is None:
            if self.scan_missing_since is None:
                self.scan_missing_since = time.monotonic()
                self.log("Accessibility unavailable; observing only until the selected host is readable.", "warn")
            self.idle_since = None
            self.emit("status", dict(action="scan_missing", busy=False, limit=None, reset=None))
            return
        if self.scan_missing_since is not None:
            self.log("Accessibility recovered after %ds." % (time.monotonic() - self.scan_missing_since))
            self.scan_missing_since = None
        state = read_state(doc, self.cfg.get("goal_done_marker"))
        tail = last_assistant_text(doc, state.prompt) if state.prompt is not None else ""
        state = refine_state(state, tail, self.cfg.get("goal_done_marker"))
        state = apply_current_errors(doc, state)
        action, target = decide_action(state, self.cfg)
        self._note_activity(state, tail)
        if state.auth_error and not state.busy:
            self.log("Authentication/permission error; fix provider credentials or access manually.", "warn")
            self._stop_watching()
            return
        if self.pending_send:
            if self.pending_since is not None and time.monotonic() - self.pending_since >= self.cfg.get("send_ack_timeout_s", 120):
                if not self.ack_warned:
                    self.log("Acknowledgement delayed; observing for late evidence. No replay will be attempted.", "warn")
                    self.ack_warned = True
                self.emit("status", dict(action="ack_pending", busy=False, limit=None, reset=None))
            return
        self.emit("status", dict(
            action=action, busy=state.busy, limit=state.limit_phrase,
            reset=str(state.limit_reset) if state.limit_reset else None,
            context=state.context_phrase))
        decision = goal_decision(self.cfg.get("goal", ""), state.goal_done and self.goal_acknowledged and not (state.busy or state.retry or state.resume or state.approve or state.limit_phrase or state.context_phrase or state.auth_error),
                                 self.goal_sends, self.cfg.get("goal_max_sends", 30))
        if decision == "stop_done":
            self.log("Goal marker observed; stopping watcher. Verify acceptance evidence independently.")
            self._stop_watching()
            return
        if decision == "stop_cap" and not state.busy:
            self.log("Goal send cap (%d) reached without the marker; stopping."
                     % self.cfg.get("goal_max_sends", 30), "warn")
            self._stop_watching()
            return
        if state.busy:
            return
        if self.focus_paused:
            if user32.GetForegroundWindow() != self.hwnd or self.guard.user_busy():
                self.emit("status", dict(action="focus_paused", busy=False, limit=None, reset=None))
                return
            self.focus_paused = False
            self.focus_deferrals = 0
            self.focus_retry_at = time.monotonic()
            self.idle_since = None
        if state.context_phrase and not state.limit_phrase and not state.approve:
            if self.cfg.get("auto_handover") and not self.handover_active:
                self._handover(state)
            else:
                self.log("Context exhausted; enable tested handover or recover manually.", "warn")
                self._stop_watching()
            return
        if action == "resume":
            self.log('Clicking "Resume Task".')
            self.ui.click(target)
        elif action == "approve":
            self.log('Clicking "Approve" on a permission prompt.')
            self.ui.click(target)
        elif action == "retry":
            self._handle_retry(target)
        elif action == "wait_limit":
            self._handle_limit(state)
        elif action == "send":
            self._handle_send(state)

    def _handle_retry(self, button):
        now = time.monotonic()
        if now < self.retry_wait_until:
            return
        if self.retry_count >= self.cfg.get("max_retries", 6):
            try:
                if not self.limit_seen_at and self.cfg.get("auto_model_switch") and self.ui.switch_model(self.cfg.get("model_fallback_labels", [])):
                    self.log("Verified model fallback; restarting bounded retry budget.")
                    self.retry_count = 0
                    self.retry_wait_until = now + self.cfg.get("api_retry_wait_s", 30)
                    return
            except Exception:
                pass
            self.log("Retry cap reached; model switch unavailable or unverified. Stopping.", "warn")
            self._stop_watching()
            return
        self.log("API error with a Retry button; clicking it.")
        self.ui.click(button)
        self.retry_count += 1
        wait = min(self.cfg.get("api_retry_wait_s", 30) * self.retry_count,
                   self.cfg.get("retry_wait_s", 600))
        self.retry_wait_until = now + wait

    def _handle_limit(self, state):
        now = dt.datetime.now()
        if self.limit_seen_at is None:
            self.limit_seen_at = now
        if self.reset_at is None:
            if self.cfg.get("freeinference_daily_reset") and re.search(r"daily cost quota exceeded|daily quota exceeded|daily_quota_exceeded", state.limit_phrase or "", re.I):
                utc = dt.datetime.now(dt.timezone.utc)
                self.reset_at = (utc + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).astimezone().replace(tzinfo=None)
            else:
                self.reset_at = state.limit_reset
        if self.reset_at is None:
            if now - self.limit_seen_at >= dt.timedelta(minutes=self.cfg.get("max_unknown_limit_minutes", 30)):
                self.log("Limit reset unknown; stopping instead of retrying blindly.", "warn")
                self._stop_watching()
        elif now >= self.reset_at + dt.timedelta(seconds=self.cfg.get("send_delay_after_reset_s", 60)):
            if state.retry is not None and self.cfg.get("auto_retry"):
                self._handle_retry(state.retry)
            elif not state.approve and not state.resume and state.prompt:
                self._send_resume_message()

    def _handle_send(self, state):
        now = time.monotonic()
        if self.focus_paused:
            if user32.GetForegroundWindow() != self.hwnd or self.guard.user_busy():
                self.idle_since = None
                self.emit("status", dict(action="focus_paused", busy=False, limit=None, reset=None))
                return
            self.focus_paused = False
            self.focus_deferrals = 0
            self.focus_retry_at = now
            self.idle_since = None
            self.log("Selected host foreground restored; restarting idle timer.")
        if self.idle_since is None:
            self.idle_since = now
        quiet_s = self.cfg.get("idle_quiet_s", 180)
        if now >= self.focus_retry_at and now - self.idle_since >= quiet_s:
            self.log(f"Task idle for {quiet_s} s; sending the continue message.")
            self._send_message()

    def _send_resume_message(self):
        self.log("Limit reset; sending the resume message.")
        if self._send_message():
            self.reset_at = self.limit_seen_at = None

    def _send_now(self):
        if self.state != self.MONITORING or not self.claim:
            self.log("Start and claim the selected window before manual resume.", "warn")
            return
        if self.hwnd is None:
            self.log("No window selected.", "warn")
            return
        try:
            root = self.ui.snapshot()
            doc = self.ui.webview_root(root)
            state = read_state(doc) if doc is not None else WebviewState()
        except Exception as exc:
            self.log(f"Cannot read the window: {exc}", "warn")
            return
        if state.approve is not None or state.resume is not None or state.retry is not None:
            self.log("A button is pending; use Resume now only for idle chats.", "warn")
            return
        self.log("Manual resume: sending the message.")
        self._send_message()

    def _send_message(self):
        if self.goal_sends >= self.cfg.get("goal_max_sends", 30) or (self.run_deadline is not None and time.monotonic() >= self.run_deadline):
            self.log("Send budget or deadline reached; no continuation sent.", "warn")
            self._stop_watching()
            return False
        if self.focus_paused or time.monotonic() < self.focus_retry_at:
            return False
        try:
            root = self.ui.snapshot()
            doc = self.ui.webview_root(root)
            if doc is None:
                raise RuntimeError("Cline webview not found")
            state = read_state(doc, self.cfg.get("goal_done_marker"))
            if (state.prompt is None or state.busy or state.approve or state.resume or state.retry or
                    self.pending_send or not self.claim or self._stop_event.is_set() or not self.cmds.empty()):
                raise RuntimeError("Composer unavailable, busy or previous send unconfirmed")
            message = self.cfg.get("message", "")
            if self.cfg.get("goal") and not self.goal_sent:
                message = ("Work toward this goal: %s\nWhen the goal is fully reached, "
                           "end your message with exactly: %s\n\n%s"
                           % (self.cfg["goal"],
                              self.cfg.get("goal_done_marker", "GOAL REACHED"), message))
            if not self.cfg.get("dry_run"):
                self._reserve_campaign_send()
                self.pending_tail = last_assistant_text(doc, state.prompt)
                self.goal_acknowledged = False
                self.pending_since = time.monotonic()
                self.ack_warned = False
                self.pending_send = True
            self.ui.send(state.prompt, message)
            self.focus_deferrals = 0
            self.focus_retry_at = 0.0
            self.goal_sent = True
            if self.campaign is None:
                self.goal_sends += 1
            self.idle_since = None
            self.retry_count = 0
            self.emit("status", dict(action="sent", busy=False, limit=None, reset=None))
            self.log("Message sent (%d under the current goal)." % self.goal_sends)
            return True
        except BudgetBlocked as exc:
            self.log("Campaign blocked: %s" % exc, "warn")
            self._stop_watching()
            return False
        except BeforeWriteDeferred as exc:
            try:
                self._settle_campaign_send(no_write=True)
            except Exception:
                self.log("Could not release durable send reservation; inspect before restarting.", "warn")
                self._stop_watching()
                return False
            self.pending_send = False
            self.pending_since = None
            self.focus_deferrals += 1
            self.focus_retry_at = time.monotonic() + 15
            self.log("Send deferred before writing (%d/3): %s" % (self.focus_deferrals, exc), "warn")
            if self.focus_deferrals >= 3:
                self.log("Focus retry cap reached; monitoring paused until selected host is foreground and input is quiet.", "warn")
                self.focus_paused = True
                self.idle_since = None
                self.emit("status", dict(action="focus_paused", busy=False, limit=None, reset=None))
            else:
                self.emit("status", dict(action="focus_retry", busy=False, limit=None, reset=None))
            return False
        except RuntimeError as exc:
            self.log(f"Send failed: {exc}", "warn")
        except Exception as exc:
            self.log(f"Send failed: {exc!r}", "warn")
        if self.pending_send or self.campaign_pending or self.campaign is not None:
            self.log("Send outcome uncertain or campaign storage unavailable; inspect the composer/session before restarting.", "warn")
            self._stop_watching()
            self.emit("status", dict(action="send_uncertain", busy=False, limit=None, reset=None))
        return False

    def _handover(self, state):
        """Bounded rollover. Hard overflow uses a pre-existing safe checkpoint."""
        if self.cfg.get("dry_run"):
            self.log("DRY-RUN: would consider context handover; no chat navigation")
            self._stop_watching()
            return
        if (self.handover_count >= self.cfg.get("max_handovers", 4) or
                self.goal_sends >= self.cfg.get("goal_max_sends", 30)):
            self.log("Handover or total send cap reached.", "warn")
            self._stop_watching()
            return
        self.handover_active = True
        self.handover_attempts += 1
        def cancelled():
            return (self._stop_event.is_set() or not self.cmds.empty() or
                    (self.run_deadline is not None and time.monotonic() >= self.run_deadline))
        try:
            doc = self.ui.webview_root(self.ui.snapshot())
            if doc is None or cancelled():
                raise RuntimeError("Handover target unavailable")
            st = read_state(doc)
            old_tail = last_assistant_text(doc, st.prompt)
            st = refine_state(st, old_tail)
            st = apply_current_errors(doc, st)
            if st.busy or st.approve or st.limit_phrase or st.auth_error or not st.context_phrase:
                raise RuntimeError("Context recovery state changed")
            handover = read_checkpoint(self.cfg.get("handover_checkpoint_path", ""))
            if not handover:
                # A hard-rejected prompt cannot reliably generate another prompt.
                if st.retry or st.resume or not st.prompt:
                    raise RuntimeError("Hard overflow: configure a sanitized checkpoint before rollover")
                if self.goal_sends + 2 > self.cfg.get("goal_max_sends", 30):
                    raise RuntimeError("Insufficient send budget for summary and rollover")
                self._reserve_campaign_send()
                if self.campaign is None:
                    self.goal_sends += 1
                self.ui.send(st.prompt, self.cfg.get("handover_request_text", ""))
                deadline = time.monotonic() + self.cfg.get("handover_max_wait_s", 300)
                while time.monotonic() < deadline and not cancelled():
                    self.heartbeat()
                    if self._stop_event.wait(1) or cancelled():
                        break
                    doc = self.ui.webview_root(self.ui.snapshot())
                    if doc is None:
                        continue
                    st = read_state(doc)
                    tail = last_assistant_text(doc, st.prompt)
                    st = apply_current_errors(doc, refine_state(st, tail))
                    if st.retry or st.resume or st.limit_phrase or st.approve or st.auth_error:
                        break
                    if tail and tail != old_tail and st.handover_ready and not st.busy:
                        self._settle_campaign_send()
                        handover = tail
                        break
            if cancelled() or not handover:
                raise RuntimeError("No fresh handover available; old chat retained")
            # Re-read immediately before navigation; require evidence of old turns.
            doc = self.ui.webview_root(self.ui.snapshot())
            if doc is None or not assistant_anchors(doc):
                raise RuntimeError("Cannot establish the old conversation identity")
            st = read_state(doc)
            st = apply_current_errors(doc, st)
            if st.busy or st.approve or st.limit_phrase or st.auth_error or cancelled():
                raise RuntimeError("Conversation no longer safe to leave")
            new_btn = unique_named(doc.walk(), "New session", ("ButtonControl",))
            if new_btn is None:
                raise RuntimeError("Unique New session button not found")
            if self.campaign is not None:
                self.handover_count = self.campaign.reserve_handover()
            self.ui.click(new_btn)
            if self.campaign is None:
                self.handover_count += 1
            deadline = time.monotonic() + self.cfg.get("new_session_wait_s", 20)
            fresh = None
            consecutive = 0
            while time.monotonic() < deadline and not cancelled():
                self.heartbeat()
                if self._stop_event.wait(0.5) or cancelled():
                    break
                candidate = self.ui.webview_root(self.ui.snapshot())
                if candidate is None:
                    consecutive = 0
                    continue
                st = apply_current_errors(candidate, read_state(candidate))
                if fresh_session_candidate(candidate, st, self.ui._value(st.prompt) if st.prompt else None):
                    consecutive += 1
                    if consecutive >= 2:
                        fresh = st
                        break
                else:
                    consecutive = 0
            if fresh is None or cancelled():
                raise RuntimeError("Fresh empty chat not confirmed; nothing sent")
            message = self.cfg.get("handover_continue_text", "") + "\n\n" + handover
            if self.cfg.get("goal"):
                message += ("\n\nWork toward this goal: %s\nWhen independently verified, "
                            "end your message with exactly: %s" %
                            (self.cfg["goal"], self.cfg.get("goal_done_marker", "GOAL REACHED")))
            message += "\n\n" + self.cfg.get("message", "")
            self.pending_tail = ""
            self.pending_since = time.monotonic()
            self.pending_send = True
            self.goal_acknowledged = False
            self._reserve_campaign_send()
            if self.campaign is None:
                self.goal_sends += 1
            self.ui.send(fresh.prompt, message)
            self.goal_sent = True
            self.idle_since = None
            self.reset_at = self.limit_seen_at = None
            self.log("Handover sent after two fresh-chat checks; awaiting acknowledgement.")
        except Exception as exc:
            # No transcript contents in logs. No blind retry after uncertain navigation.
            self.log("Handover stopped: %s" % type(exc).__name__, "warn")
            self._stop_watching()
        finally:
            self.handover_active = False

    def _note_activity(self, state, tail=""):
        """Anything pending (button, notice, busy turn) resets the idle clock."""
        if state.busy or state.approve or state.retry or state.resume or state.limit_phrase:
            self.idle_since = None
        if self.pending_send and (state.busy or state.retry or state.resume or state.limit_phrase or state.context_phrase or state.auth_error or (tail and tail != self.pending_tail)):
            self._settle_campaign_send()
            self.pending_send = False
            self.pending_since = None
            if self.ack_warned:
                self.log("Delayed continuation acknowledgement observed; resuming monitoring.")
            self.ack_warned = False
            self.goal_acknowledged = bool(tail and tail != self.pending_tail and not (state.retry or state.limit_phrase or state.context_phrase))
        elif self.goal_sent and tail and tail != self.pending_tail and not (state.retry or state.limit_phrase or state.context_phrase):
            self.goal_acknowledged = True
        if not state.retry and not state.limit_phrase:
            self.retry_count = 0
            self.retry_wait_until = 0
        if not state.limit_phrase:
            self.reset_at = self.limit_seen_at = None


# --- the window ----------------------------------------------------------------

DARK_BG, DARK_FG, ACCENT = "#1e1f22", "#e6e6e6", "#4cc38a"


class App(tk.Tk):
    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.title("Cline Auto-Resume")
        self.configure(bg=DARK_BG)
        self.geometry("590x830")
        self.minsize(490, 650)
        self.worker = MonitorWorker(queue.Queue(), cfg)
        self.windows = []
        self._build()
        self.worker.start()
        self.resources = None
        if cfg.get("monitor_chrome", True):
            self.resources = ResourceMonitor(self.worker.emit, cfg.get("resource_interval_s", 30),
                                             cfg.get("minimum_free_ram_mib", 1200))
            self.resources.start()
        self.after(200, self._poll)

    def _build(self):
        pad = dict(padx=10, pady=4)
        top = tk.Frame(self, bg=DARK_BG)
        top.pack(fill="x", **pad)
        tk.Label(top, text="App window:", bg=DARK_BG, fg=DARK_FG).pack(side="left")
        self.window_var = tk.StringVar()
        self.window_box = ttk.Combobox(top, textvariable=self.window_var, width=38, state="readonly")
        self.window_box.pack(side="left", padx=6)
        tk.Button(top, text="Refresh", bg="#2b2d31", fg=DARK_FG,
                  command=self.refresh_windows).pack(side="left")

        self.status_var = tk.StringVar(value="IDLE — pick a window and press Start")
        tk.Label(self, textvariable=self.status_var, bg=DARK_BG, fg=ACCENT,
                 wraplength=390, justify="left").pack(fill="x", **pad)

        self.resource_var = tk.StringVar(value="Chrome/RAM: awaiting sample" if self.cfg.get("monitor_chrome", True) else "Chrome/RAM monitoring disabled")
        self.resource_label = tk.Label(self, textvariable=self.resource_var, bg=DARK_BG, fg=DARK_FG,
                                       wraplength=470, justify="left")
        self.resource_label.pack(fill="x", **pad)
        self.resource_details_var = tk.StringVar(value="")
        tk.Label(self, textvariable=self.resource_details_var, bg=DARK_BG, fg=DARK_FG,
                 wraplength=510, justify="left").pack(fill="x", **pad)
        self.clock_var = tk.StringVar(value="")
        tk.Label(self, textvariable=self.clock_var, bg=DARK_BG, fg=DARK_FG,
                 font=("Segoe UI", 22, "bold")).pack(pady=6)

        buttons = tk.Frame(self, bg=DARK_BG)
        buttons.pack(**pad)
        tk.Button(buttons, text="Start", width=10, bg="#235543", fg="white",
                  command=self._start_selected).pack(side="left", padx=4)
        tk.Button(buttons, text="Stop", width=10, bg="#5a2323", fg="white",
                  command=lambda: self.worker.command("stop")).pack(side="left", padx=4)
        tk.Button(buttons, text="Resume now…", width=14, bg="#2b2d31", fg=DARK_FG,
                  command=lambda: self.worker.command("send_now")).pack(side="left", padx=4)

        options = tk.LabelFrame(self, text="Options", bg=DARK_BG, fg=DARK_FG)
        options.pack(fill="x", **pad)
        self.option_vars = {}
        self.option_buttons = {}
        self.option_labels = {}
        for key, label in (
                ("auto_resume", 'Click "Resume Task" automatically'),
                ("auto_approve", 'Click "Approve" on permission prompts'),
                ("auto_retry", 'Click "Retry" after API errors'),
                ("auto_continue", 'Send the message when the task sits idle'),
                ("auto_handover", 'Start a fresh chat when the context fills (handover)'),
                ("dry_run", "Dry run — report actions, click and type nothing")):
            var = tk.BooleanVar(value=bool(self.cfg.get(key)))
            self.option_vars[key] = var
            self.option_labels[key] = label
            # Explicit ON/OFF text works even when a theme hides check marks.
            btn = ttk.Checkbutton(options, variable=var, onvalue=True, offvalue=False,
                                  command=self._save_options)
            self.option_buttons[key] = btn
            btn.pack(fill="x", anchor="w", padx=4, pady=1)
        self._sync_option_labels()


        tk.Label(self, text="Goal (sent with the first message; empty = no goal):",
                 bg=DARK_BG, fg=DARK_FG).pack(anchor="w", **pad)
        self.goal_var = tk.StringVar(value=self.cfg.get("goal", ""))
        tk.Entry(self, textvariable=self.goal_var, bg="#2b2d31", fg=DARK_FG,
                 insertbackground=DARK_FG).pack(fill="x", padx=10)
        self.goal_var.trace_add("write", lambda *_: self._save_options())
        settings = tk.Frame(self, bg=DARK_BG)
        settings.pack(fill="x", padx=10, pady=4)
        tk.Button(settings, text="15-hour preset", bg="#235543", fg="white",
                  command=self._long_run_preset).pack(side="left", fill="x", expand=True, padx=(0,4))
        tk.Button(settings, text="Night / model settings", bg="#2b2d31", fg=DARK_FG,
                  command=self._night_settings).pack(side="left", fill="x", expand=True)
        self.run_settings_var = tk.StringVar()
        tk.Label(self, textvariable=self.run_settings_var, bg=DARK_BG, fg=DARK_FG,
                 wraplength=540, justify="left").pack(fill="x", padx=10)
        self._show_run_settings()

        tk.Label(self, text="Message to send:", bg=DARK_BG, fg=DARK_FG).pack(anchor="w", **pad)
        self.message_box = tk.Text(self, height=3, bg="#2b2d31", fg=DARK_FG,
                                   insertbackground=DARK_FG, wrap="word")
        self.message_box.insert("1.0", self.cfg.get("message", ""))
        self.message_box.pack(fill="x", padx=10)
        self.message_box.bind("<KeyRelease>", lambda _e: self._save_options())

        tk.Label(self, text="Log:", bg=DARK_BG, fg=DARK_FG).pack(anchor="w", **pad)
        self.log_box = tk.Listbox(self, bg="#151619", fg=DARK_FG, height=8)
        self.log_box.pack(fill="both", expand=True, padx=10, pady=(0, 10))

    def _show_run_settings(self):
        self.run_settings_var.set("Runtime: %d min | Idle: %ds | Scan: %ds | Sends: %d | RAM warning: %d MiB" % (
            self.cfg["max_run_minutes"], self.cfg["idle_quiet_s"], self.cfg["scan_interval_s"],
            self.cfg["goal_max_sends"], self.cfg["minimum_free_ram_mib"]))

    def _apply_run_options(self, payload):
        # Apply the preset to existing saved configs and visible controls, not only defaults.
        self.cfg.update(payload)
        for key, var in self.option_vars.items():
            if key in payload:
                var.set(payload[key])
        self._sync_option_labels()
        self._show_run_settings()
        self.worker.command("config", payload.copy())
        save_config(self.cfg)
        if any(key in payload for key in ("monitor_chrome", "resource_interval_s", "minimum_free_ram_mib")):
            if self.resources is not None:
                self.resources.shutdown()
            self.resources = None
            if self.cfg["monitor_chrome"]:
                self.resources = ResourceMonitor(self.worker.emit, self.cfg["resource_interval_s"],
                                                 self.cfg["minimum_free_ram_mib"])
                self.resources.start()

    def _long_run_preset(self):
        if self.worker.state != self.worker.IDLE:
            messagebox.showwarning("Stop first", "Stop watching before applying a preset.", parent=self)
            return
        if not messagebox.askyesno("15-hour preset", "Apply 900-minute runtime, 500 sends, 30-second idle delay, 10-second scans and 1400 MiB RAM warning? Dry run will be ON. Auto-approve, model fallback and context handover will be OFF until explicitly tested. Your goal, message and checkpoint path are preserved; edit any old deadline in the chat yourself.", parent=self):
            return
        free = messagebox.askyesno("FreeInference", "Is the selected session using FreeInference? Enable its midnight UTC quota recovery?", parent=self)
        self._apply_run_options(long_run_options(free))
        self.status_var.set("15-hour preset saved. Test in dry run before enabling live actions.")

    def _night_settings(self):
        if self.worker.state != self.worker.IDLE:
            messagebox.showwarning("Stop first", "Stop watching before changing model and runtime settings.", parent=self)
            return
        minutes = simpledialog.askinteger("Night budget", "Maximum minutes (1–1440):", parent=self,
                                          initialvalue=self.cfg["max_run_minutes"], minvalue=1, maxvalue=1440)
        if minutes is None:
            return
        timing = {}
        for key, title, minimum, maximum in (
                ("idle_quiet_s", "Idle seconds", 10, 3600),
                ("scan_interval_s", "Scan seconds", 5, 120),
                ("goal_max_sends", "Maximum continuation sends", 1, 1000),
                ("max_retries", "Retries before stopping or switching model", 1, 20),
                ("max_handovers", "Maximum context handovers", 1, 30)):
            value = simpledialog.askinteger(title, title, parent=self, initialvalue=self.cfg[key],
                                            minvalue=minimum, maxvalue=maximum)
            if value is None:
                return
            timing[key] = value
        campaign_id = simpledialog.askstring("Durable campaign ID", "Optional unique campaign ID. Reuse only for the same inspected chat and goal. Blank = per-run limits. An uncertain send blocks restart.", parent=self, initialvalue=self.cfg["campaign_id"])
        if campaign_id is None:
            return
        campaign_id = campaign_id.strip()
        if len(campaign_id) > 128:
            messagebox.showerror("Campaign ID", "Use at most 128 characters.", parent=self)
            return
        labels = simpledialog.askstring("Model fallback", "Exact UIA picker labels, comma separated (current model first). Leave empty to disable:",
                                        initialvalue=", ".join(self.cfg["model_fallback_labels"]), parent=self)
        if labels is None:
            return
        models = [label.strip() for label in labels.split(",") if label.strip()]
        if len(models) != len(set(models)):
            messagebox.showerror("Duplicate label", "Model labels must be unique.", parent=self)
            return
        enable = len(models) > 1 and messagebox.askyesno("Experimental fallback",
                    "Enable only after you have verified these exact labels in a disposable chat. Enable now?", parent=self)
        free = messagebox.askyesno("FreeInference", "Is this session using FreeInference? Only then enable midnight UTC quota recovery.", parent=self)
        checkpoint = simpledialog.askstring("Sanitized checkpoint", "Optional path to an operator-approved progress text file for hard context rollover:",
                                            initialvalue=self.cfg["handover_checkpoint_path"], parent=self)
        if checkpoint is None:
            return
        checkpoint = checkpoint.strip()
        if checkpoint and not read_checkpoint(checkpoint):
            messagebox.showerror("Checkpoint unavailable", "Select an existing, nonempty UTF-8 sanitized checkpoint (at most 24,000 bytes). No changes were saved.", parent=self)
            return
        payload = {**timing, "campaign_id": campaign_id, "handover_checkpoint_path": checkpoint,
                   "max_run_minutes": minutes, "model_fallback_labels": models,
                   "auto_model_switch": enable, "freeinference_daily_reset": free}
        if not checkpoint:
            payload["auto_handover"] = False
        self._apply_run_options(payload)

    def _sync_option_labels(self):
        for key, button in self.option_buttons.items():
            button.configure(text=("ON  | " if self.option_vars[key].get() else "OFF | ") + self.option_labels[key])

    def _start_selected(self):
        if self.worker.watchdog_latched:
            self.status_var.set("Watcher stalled — close and reopen after inspecting the chat.")
            return
        index = self.window_box.current()
        if not 0 <= index < len(self.windows):
            self.status_var.set("Select a real Cline host and refresh if needed.")
            return
        if self.worker.state != self.worker.IDLE:
            return
        if self.option_vars["auto_handover"].get() and not read_checkpoint(self.cfg["handover_checkpoint_path"]):
            self.status_var.set("Handover requires an existing sanitized checkpoint. Configure it or disable handover.")
            return
        self._save_options()
        self.worker.command("select_window", self.windows[index][0])
        self.worker.command("start")

    def _save_options(self):
        self._sync_option_labels()
        payload = {key: var.get() for key, var in self.option_vars.items()}
        payload["goal"] = self.goal_var.get().strip()
        payload["message"] = self.message_box.get("1.0", "end").strip() or \
            DEFAULT_CONFIG["message"]
        self.cfg.update(payload)
        self.worker.command("config", payload)
        save_config(self.cfg)

    def refresh_windows(self):
        self.worker.command("refresh_windows")

    def _poll(self):
        try:
            while True:
                kind, data = self.worker.out.get_nowait()
                if kind == "log":
                    line, level = data
                    self.log_box.insert("end", line)
                    if self.log_box.size() > 500:
                        self.log_box.delete(0)
                    self.log_box.see("end")
                elif kind == "windows":
                    old_index = self.window_box.current()
                    selected = self.windows[old_index][0] if 0 <= old_index < len(self.windows) else None
                    self.windows = data
                    names = ["%s [hwnd %s]" % (t[:55], h) for h, t in data]
                    self.window_box["values"] = names
                    match = next((i for i, (h, _) in enumerate(data) if h == selected), None)
                    if match is not None:
                        self.window_box.current(match)
                    elif len(names) == 1:
                        self.window_box.current(0)
                    else:
                        self.window_box.set("")
                elif kind == "status":
                    self._show_status(data)
                elif kind == "resources":
                    text, low = data
                    self.resource_var.set(text)
                    self.resource_label.configure(fg="#ffb86c" if low else DARK_FG)
                elif kind == "resource_details":
                    self.resource_details_var.set(data)
                elif kind == "resource_warning":
                    self.worker.log(data, "warn")
        except queue.Empty:
            pass
        stalled = self.worker.check_heartbeat()
        if stalled:
            self.status_var.set("UI Automation stalled — actions disabled. Inspect chat, then reopen.")
        if hasattr(self, "supervisor_heartbeat"):
            self.supervisor_heartbeat.write("stalled" if stalled else "alive")
        self.after(200, self._poll)

    def _show_status(self, info):
        action = info.get("action")
        text = {
            "observe": "Watching — the task is running or waiting on nothing I act on.",
            "resume": 'Clicking "Resume Task"…',
            "approve": 'Clicking "Approve"…',
            "retry": 'Clicking "Retry"…',
            "wait_limit": "Limit hit — waiting for the reset.",
            "send": "Task idle — will send the continue message.",
            "sent": "Message sent — watching for the next state.",
            "focus_retry": "Focus not verified; no text sent. Retrying within limit.",
            "focus_paused": "Paused for focus — select the intended chat and leave it foreground.",
            "ack_pending": "Waiting for delayed send evidence — no duplicate continuation.",
            "scan_missing": "Accessibility unavailable — observing only.",
            "stopped": "IDLE — watcher stopped.",
            "send_uncertain": "STOPPED — inspect composer before restarting.",
            "goal_done": "GOAL REACHED — stopped watching.",
        }.get(action, "Watching…")
        if info.get("limit"):
            text += f"  ({info['limit'][:60]})"
        self.status_var.set(text)
        reset = info.get("reset")
        if action == "wait_limit" and reset:
            self.clock_var.set(f"resets {reset[11:16]}")
        else:
            self.clock_var.set("")

    def on_close(self):
        if hasattr(self, "supervisor_heartbeat"):
            self.supervisor_heartbeat.write("closing", force=True)
        if self.resources is not None:
            self.resources.shutdown()
        self.worker.shutdown()
        self.worker.join(timeout=2)
        save_config(self.cfg)
        self.destroy()


def load_config(path=None, defaults=None):
    path = path or CONFIG_PATH
    cfg = dict(DEFAULT_CONFIG if defaults is None else defaults)
    try:
        with open(path, "r", encoding="utf-8") as f:
            for key, value in json.load(f).items():
                if key in cfg:
                    cfg[key] = value
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    for key, default in (DEFAULT_CONFIG if defaults is None else defaults).items():
        if type(cfg.get(key)) is not type(default) or (type(default) is int and cfg[key] <= 0):
            cfg[key] = default
    return cfg


def save_config(cfg, path=None):
    path = path or CONFIG_PATH
    data = {key: cfg.get(key) for key in DEFAULT_CONFIG}
    try:
        temp = path + ".%d.tmp" % os.getpid()
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(temp, path)
    except OSError:
        pass


def main():
    cfg = load_config()
    app = App(cfg)
    app.supervisor_heartbeat = HeartbeatWriter.from_environment()
    app.supervisor_heartbeat.write("alive", force=True)
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.after(100, app.refresh_windows)
    app.mainloop()


if __name__ == "__main__":
    main()

