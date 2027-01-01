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
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from tkinter import ttk, messagebox, simpledialog
from resource_monitor import ResourceMonitor

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "cline_auto_continue_config.json")
LOG_PATH = os.path.join(BASE_DIR, "cline_auto_continue.log")

DEFAULT_CONFIG = {
    "language": "en",
    "host_mode": "auto",           # "auto" | "cline" | "chatgpt"
    "chatgpt_unlimited": True,     # bypass FreeInference caps, slot gates, and send/run limits on ChatGPT/Dots hosts
    "unlimited_mode": False,       # force unlimited mode regardless of host
    "watch_browser_chatgpt": True, # include Chrome/Edge windows explicitly titled ChatGPT or OpenAI Dots
    "project_name": "",
    "auto_start": False,
    "scan_interval_s": 20,
    "send_delay_after_reset_s": 60,
    "message": ("You were interrupted. Please continue from where you left off "
                "if possible autonomously."),
    "auto_resume": True,          # click "Resume Task" when a task is resumable
    "auto_approve": False,        # click "Approve" when Cline asks for permission
    "auto_retry": True,           # click "Retry" after an API error
    "api_retry_wait_s": 30,
    "max_retries": 6,
    "network_retry_wait_s": 30,
    "max_network_retries": 120,
    "stop_on_network_cap": False,
    "network_probe_on_error": True,
    "network_probe_on_send": False,
    "max_focus_deferrals": 3,
    "max_run_minutes": 360,
    "monitor_chrome": True,
    "resource_interval_s": 30,
    "minimum_free_ram_mib": 1200,
    "pause_on_low_ram": False,
    "resume_free_ram_mib": 1500,
    "max_unknown_limit_minutes": 30,
    "stop_on_limit": False,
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
    "auto_handover": False,
    "handover_context_pct": 75,
    "handover_after_sends": 0,
    "prefer_fresh_handover": True,
    "max_busy_minutes": 0,
    "max_concurrent_watchers": 2,
    "max_concurrent_requests": 2,
    "workspace_dir": "",
    "intelligent_supervision": True,
    "restore_minimized_when_idle": False,
    "handover_checkpoint_path": "",  # operator-approved sanitized progress file
    "headless_attach": False,      # fall back to headless `cline-cli.exe` when UI host shows another workspace or is closed/hidden
    "headless_cli_path": "",       # optional explicit path to cline-cli.exe
    "headless_provider": "free-inference",
    "headless_model": "glm-5.3-flash",
    "headless_turn_timeout_s": 900,
    "headless_quiet_after_desktop_s": 30,
    "headless_sessions_dir": "",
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
    "chatgpt_dots_max_lanes": 1,
    "night_mode": False,
    "night_repair_grace_s": 35,
    "night_repair_cooldown_s": 15,
    "dots_slot_configs": [
        "chatgpt_dots_config.json",
    ],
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


# Explicit opt-in for ChatGPT Desktop, Codex, and OpenAI Dots (unlimited usage).
CHATGPT_DOTS_PRESET = {
    "host_mode": "chatgpt",
    "chatgpt_unlimited": True,
    "unlimited_mode": True,
    "watch_browser_chatgpt": True,
    "stop_on_limit": True,
    "freeinference_daily_reset": False,
    "headless_attach": False,
    "auto_handover": False,
    "auto_model_switch": False,
    "auto_approve": True,
    "auto_resume": True,
    "auto_retry": True,
    "auto_continue": True,
    "dry_run": True,
    "keep_awake": True,
    "max_run_minutes": 1440,
    "goal_max_sends": 10000,
    "idle_quiet_s": 1200,
    "scan_interval_s": 30,
    "chatgpt_dots_max_lanes": 1,
    "max_retries": 10,
    "api_retry_wait_s": 20,
    "send_ack_timeout_s": 120,
    "monitor_chrome": True,
    "resource_interval_s": 30,
    "minimum_free_ram_mib": 500,
    "pause_on_low_ram": False,
    "restore_minimized_when_idle": True,
    "resume_free_ram_mib": 650,
}


def long_run_options(freeinference):
    return {**LONG_RUN_PRESET, "freeinference_daily_reset": bool(freeinference)}


def chatgpt_dots_options(dry_run=True):
    return {**CHATGPT_DOTS_PRESET, "dry_run": bool(dry_run)}


user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
dwmapi = getattr(ctypes.windll, "dwmapi", None)
WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

# Explicit pointer-sized return and argument types on 64-bit Windows.
for _dll, _name, _restype, _args in (
    (kernel32, "CreateMutexW", ctypes.wintypes.HANDLE, [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]),
    (kernel32, "OpenMutexW", ctypes.wintypes.HANDLE, [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]),
    (kernel32, "CloseHandle", ctypes.wintypes.BOOL, [ctypes.wintypes.HANDLE]),
    (kernel32, "OpenProcess", ctypes.wintypes.HANDLE, [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]),
    (kernel32, "GetExitCodeProcess", ctypes.wintypes.BOOL, [ctypes.wintypes.HANDLE, ctypes.POINTER(ctypes.wintypes.DWORD)]),
    (kernel32, "QueryFullProcessImageNameW", ctypes.wintypes.BOOL, [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.wintypes.LPWSTR, ctypes.POINTER(ctypes.wintypes.DWORD)]),
    (user32, "GetClassNameW", ctypes.c_int, [ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR, ctypes.c_int]),
    (kernel32, "ReleaseMutex", ctypes.wintypes.BOOL, [ctypes.wintypes.HANDLE]),
    (kernel32, "WaitForSingleObject", ctypes.wintypes.DWORD, [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]),
    (kernel32, "GlobalAlloc", ctypes.wintypes.HANDLE if hasattr(ctypes.wintypes, "HANDLE") else ctypes.c_void_p, [ctypes.wintypes.UINT, ctypes.c_size_t]),
    (kernel32, "GlobalLock", ctypes.c_void_p, [ctypes.c_void_p]),
    (kernel32, "GlobalUnlock", ctypes.wintypes.BOOL, [ctypes.c_void_p]),
    (kernel32, "GlobalFree", ctypes.c_void_p, [ctypes.c_void_p]),
    (kernel32, "SetThreadExecutionState", ctypes.wintypes.DWORD, [ctypes.wintypes.DWORD]),
    (user32, "SetClipboardData", ctypes.wintypes.HANDLE, [ctypes.wintypes.UINT, ctypes.wintypes.HANDLE]),
    (user32, "OpenClipboard", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND]),
    (user32, "EmptyClipboard", ctypes.wintypes.BOOL, []),
    (user32, "CloseClipboard", ctypes.wintypes.BOOL, []),
    (user32, "GetForegroundWindow", ctypes.wintypes.HWND, []),
    (user32, "SetForegroundWindow", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND]),
    (user32, "BringWindowToTop", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND]),
    (user32, "SetWindowPos", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND, ctypes.wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.wintypes.UINT]),
    (user32, "AttachThreadInput", ctypes.wintypes.BOOL, [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD, ctypes.wintypes.BOOL]),
    (user32, "IsWindow", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND]),
    (user32, "IsWindowVisible", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND]),
    (user32, "IsIconic", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND]),
    (user32, "ShowWindow", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND, ctypes.c_int]),
    (user32, "GetWindowThreadProcessId", ctypes.wintypes.DWORD, [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)]),
    (kernel32, "GetCurrentThreadId", ctypes.wintypes.DWORD, []),
    (user32, "GetWindowTextLengthW", ctypes.c_int, [ctypes.wintypes.HWND]),
    (user32, "GetWindowTextW", ctypes.c_int, [ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR, ctypes.c_int]),
    (user32, "SendMessageTimeoutW", ctypes.c_size_t, [ctypes.wintypes.HWND, ctypes.wintypes.UINT, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM, ctypes.wintypes.UINT, ctypes.wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]),
    (user32, "GetWindowRect", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.RECT)]),
    (user32, "EnumWindows", ctypes.wintypes.BOOL, [WNDENUMPROC, ctypes.wintypes.LPARAM]),
    (user32, "EnumChildWindows", ctypes.wintypes.BOOL, [ctypes.wintypes.HWND, WNDENUMPROC, ctypes.wintypes.LPARAM]),
    (user32, "GetLastInputInfo", ctypes.wintypes.BOOL, [ctypes.c_void_p]),
    (kernel32, "GetTickCount", ctypes.wintypes.DWORD, []),
):
    _fn = getattr(_dll, _name)
    _fn.restype, _fn.argtypes = _restype, _args

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
CONCURRENT_SLOTS_PATH = os.path.join(BASE_DIR, ".concurrent_llm_slots.json")


def is_window_cloaked(hwnd):
    """True when Windows DWM cloaks a window on an inactive Virtual Desktop."""
    if not dwmapi or not hwnd:
        return False
    try:
        cloaked = ctypes.wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(
            ctypes.wintypes.HWND(hwnd), ctypes.c_uint(14),
            ctypes.byref(cloaked), ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def _pid_alive(pid):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    h = kernel32.OpenProcess(0x1000, False, pid)
    if not h:
        return False
    try:
        code = ctypes.wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == 259
    finally:
        kernel32.CloseHandle(h)


def _sample_free_ram_mib():
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.wintypes.DWORD),
            ("dwMemoryLoad", ctypes.wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]
    try:
        ms = MEMORYSTATUSEX()
        ms.dwLength = ctypes.sizeof(ms)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            return round(ms.ullAvailPhys / (1024 * 1024), 1)
    except Exception:
        pass
    return None


class _ConcurrentSlotGate:
    """Enforces at most N concurrent active LLM turns across all running Cline watchers."""

    def __init__(self, path=CONCURRENT_SLOTS_PATH):
        self.path = path
        self._lock = threading.Lock()
        self._mutex = kernel32.CreateMutexW(None, False, "ClineAutoResume:SlotMutex")

    def _with_lock(self, fn):
        with self._lock:
            acquired = False
            if self._mutex:
                res = kernel32.WaitForSingleObject(self._mutex, 2000)
                acquired = res in (0, 0x00000080)
            try:
                return fn()
            finally:
                if acquired:
                    kernel32.ReleaseMutex(self._mutex)

    def _read_pruned(self, now, lease_s):
        data = {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for key, item in raw.items():
                    if not isinstance(item, dict):
                        continue
                    at = float(item.get("at", 0) or 0)
                    if now - at <= lease_s and _pid_alive(item.get("pid")):
                        data[key] = item
        except Exception:
            pass
        return data

    def _write(self, data):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    @staticmethod
    def _slot_key(pid, hwnd, lane=0):
        base = f"{int(pid)}:{int(hwnd or 0)}"
        return base if int(lane or 0) == 0 else f"{base}:L{int(lane)}"

    def acquire(self, pid, hwnd, max_slots=2, lease_s=900, reserve_external=0, lane=0):
        max_slots = max(1, int(max_slots or 2))
        reserve = max(0, int(reserve_external or 0))
        key = self._slot_key(pid, hwnd, lane)
        now = time.time()
        def _op():
            slots = self._read_pruned(now, lease_s)
            if key in slots or (len(slots) + reserve) < max_slots:
                slots[key] = {"pid": int(pid), "hwnd": int(hwnd or 0), "lane": int(lane or 0), "at": now}
                self._write(slots)
                return True, len(slots) + reserve
            self._write(slots)
            return False, len(slots) + reserve
        return self._with_lock(_op)

    def release(self, pid, hwnd, lane=0):
        key = self._slot_key(pid, hwnd, lane)
        now = time.time()
        def _op():
            slots = self._read_pruned(now, 900)
            if key in slots:
                del slots[key]
                self._write(slots)
        return self._with_lock(_op)

    def release_all(self, pid, hwnd=None):
        pid_prefix = f"{int(pid)}:"
        now = time.time()
        def _op():
            slots = self._read_pruned(now, 900)
            changed = False
            for k in list(slots.keys()):
                if k.startswith(pid_prefix) and (hwnd is None or slots[k].get("hwnd") == int(hwnd or 0)):
                    del slots[k]
                    changed = True
            if changed:
                self._write(slots)
        return self._with_lock(_op)


_SLOT_GATE = _ConcurrentSlotGate()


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


CLINE_HOST_EXES = ("code.exe", "code - insiders.exe", "cline-app.exe")
CHATGPT_DESKTOP_EXES = ("chatgpt.exe", "codex.exe")
CHATGPT_BROWSER_EXES = ("chrome.exe", "msedge.exe")
HOST_EXES = CLINE_HOST_EXES + CHATGPT_DESKTOP_EXES + CHATGPT_BROWSER_EXES

_BROWSER_SUFFIX_RE = re.compile(
    r"\s+-\s+(?:(?:personal|work|profile\s+\d+)\s+-\s+)?(?:google chrome|microsoft[\u200b\s]*edge)(?:\s*-\s*incognito|\s*-\s*inprivate)?\s*$",
    re.I,
)
_JOB_TITLE_GUARD_RE = re.compile(
    r"\b(?:job application|apply\b|greenhouse|lever\.co|ashbyhq|workday|smartrecruiters|careers?\b)\b",
    re.I,
)
_CHATGPT_DOTS_EXACT_RE = re.compile(r"^(?:chatgpt|dots|openai\s+dots)$", re.I)
_CHATGPT_DOTS_BOUND_RE = re.compile(
    r"(?:^(?:chatgpt|dots|openai\s+dots)\s*[\-\u2013\u2014|·:]|"
    r"[\-\u2013\u2014|·:]\s*(?:chatgpt|dots|openai\s+dots)$|"
    r"\bopenai\s+dots\b)",
    re.I,
)
_IGNORED_WINDOW_CLASSES = {"tooltips_class32", "ime", "msctfime ui", "chrome_statustraywindow"}


def is_chatgpt_browser_title(title):
    """True only for browser windows explicitly showing ChatGPT or OpenAI Dots (never job tabs)."""
    raw = (title or "").strip()
    if not raw or _JOB_TITLE_GUARD_RE.search(raw):
        return False
    stripped = _BROWSER_SUFFIX_RE.sub("", raw).strip()
    if not stripped:
        return False
    return bool(_CHATGPT_DOTS_EXACT_RE.match(stripped) or _CHATGPT_DOTS_BOUND_RE.search(stripped))


def host_kind_for_exe(exe, title=""):
    """Classify a host window executable/title into 'chatgpt' (incl. Codex & Dots) or 'cline'."""
    exe_cf = (exe or "").strip().casefold()
    if exe_cf in CHATGPT_DESKTOP_EXES:
        return "chatgpt"
    if exe_cf in CHATGPT_BROWSER_EXES and is_chatgpt_browser_title(title):
        return "chatgpt"
    return "cline"


def host_kind_from_label(label):
    txt = (label or "").strip().casefold()
    if txt.startswith(("chatgpt /", "chatgpt —", "openai dots", "dots —")):
        return "chatgpt"
    return "cline"


def host_mode_mismatch(host_mode, actual_kind):
    mode = (host_mode or "auto").strip().casefold()
    kind = (actual_kind or "").strip().casefold()
    if mode in ("chatgpt", "cline") and kind in ("chatgpt", "cline"):
        return mode != kind
    return False


def filter_windows_for_mode(wins, host_mode="auto"):
    """Strictly restrict enumerated host windows to the configured host_mode."""
    mode = (host_mode or "auto").strip().casefold()
    if mode not in ("chatgpt", "cline"):
        return list(wins)
    out = []
    for item in wins:
        title = item[1] if len(item) >= 2 else ""
        if host_kind_from_label(title) == mode:
            out.append(item)
    return out


def is_unlimited_mode(cfg, host_kind="cline"):
    """True when ChatGPT/Dots unlimited execution or explicit unlimited_mode applies."""
    if cfg.get("unlimited_mode"):
        return True
    return host_kind == "chatgpt" and bool(cfg.get("chatgpt_unlimited", True))


CLINE_DESKTOP_EXE = r"D:\Cline\cline-app.exe"
CHATGPT_APP_AUMID = "OpenAI.Codex_2p2nqsd0c76g0!App"
CLINE_APP_AUMID = "bot.cline.app"


def launch_cline_app(workspace_dir=r"D:\Jobscraper-next", spawner=None):
    """Launch Cline Desktop (or VS Code fallback) scoped to workspace_dir without blocking."""
    ws = str(workspace_dir or r"D:\Jobscraper-next").strip() or r"D:\Jobscraper-next"
    exe = CLINE_DESKTOP_EXE if os.path.exists(CLINE_DESKTOP_EXE) else (shutil.which("cline-app.exe") or shutil.which("Code.exe") or "")
    if spawner is not None:
        return spawner("cline", exe, ws)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    if exe:
        subprocess.Popen([exe, ws], creationflags=flags, close_fds=True)
        return True, f"Launched {os.path.basename(exe)} on {ws}"
    subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{CLINE_APP_AUMID}"], creationflags=flags, close_fds=True)
    return True, "Launched Cline app via shell:AppsFolder"


def launch_chatgpt_or_dots_app(spawner=None):
    """Launch ChatGPT / Dots Desktop app (fallback https://chatgpt.com)."""
    if spawner is not None:
        return spawner("chatgpt", CHATGPT_APP_AUMID, "https://chatgpt.com")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    try:
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{CHATGPT_APP_AUMID}"], creationflags=flags, close_fds=True)
        return True, "Launched ChatGPT / Dots desktop app"
    except Exception:
        if hasattr(os, "startfile"):
            os.startfile("https://chatgpt.com")
            return True, "Opened https://chatgpt.com"
        return False, "Could not launch ChatGPT / Dots"


def _default_ps_process_lister():
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    cmd = [
        "powershell.exe", "-NoProfile", "-Command",
        "Get-CimInstance Win32_Process | Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, creationflags=no_win)
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    data = json.loads(proc.stdout)
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


def _default_pid_killer(pid):
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8, creationflags=no_win)
    return proc.returncode == 0


def close_automation_apps(workspace_dir=r"D:\Jobscraper-next", process_lister=None, pid_killer=None):
    """Stop automation keepalive, Chrome 9333 manual-cu-profile, and workspace-scoped Cline processes (never personal Chrome or Earlier)."""
    ws = str(workspace_dir or r"D:\Jobscraper-next").strip() or r"D:\Jobscraper-next"
    ws_base = os.path.basename(os.path.normpath(ws)).casefold() or "jobscraper-next"
    out_dir = os.path.join(ws, "out")
    stop_flag_written = False
    if os.path.isdir(out_dir):
        try:
            with open(os.path.join(out_dir, "overnight-keepalive.stop"), "w", encoding="utf-8") as fh:
                fh.write("stopped\n")
            stop_flag_written = True
        except Exception:
            pass
    lister = process_lister or _default_ps_process_lister
    killer = pid_killer or _default_pid_killer
    procs = []
    try:
        procs = lister() or []
    except Exception:
        procs = []
    own_pid = os.getpid()
    terminated = []
    for p in procs:
        try:
            pid = int(p.get("ProcessId") or 0)
        except Exception:
            continue
        if pid <= 0 or pid == own_pid:
            continue
        name = str(p.get("Name") or "").strip().casefold()
        cmd = str(p.get("CommandLine") or "").strip().casefold()
        if "earlier" in cmd or "antigravity" in name or "antigravity" in cmd:
            continue
        match_label = None
        if name == "chrome.exe" and "manual-cu-profile" in cmd:
            match_label = "chrome-9333"
        elif name in ("powershell.exe", "pwsh.exe") and any(k in cmd for k in ("overnight-keepalive.ps1", "ensure-cline-auto-resume.ps1", "night-guardian")):
            match_label = "keepalive-ps"
        elif name in ("cline-cli.exe", "cline-app.exe") and ws_base in cmd:
            match_label = name
        elif name == "node.exe" and any(k in cmd for k in ("cu-run-batch", "cu-fill", "cu-inspect")):
            match_label = "node-cu"
        if match_label:
            try:
                if killer(pid):
                    terminated.append((pid, match_label))
            except Exception:
                pass
    return {"stop_flag_written": stop_flag_written, "terminated": terminated}


def window_class_name(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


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
    """Chromium/Electron builds the accessibility tree only when a client asks
    for it. Send WM_GETOBJECT(OBJID_CLIENT) to each render widget first (required
    by ChatGPT Desktop / Codex), then query its children and documents."""
    import uiautomation as auto
    try:
        rws = render_widgets(win.NativeWindowHandle)
        for hwnd in rws:
            try:
                res = ctypes.c_size_t(0)
                user32.SendMessageTimeoutW(hwnd, 0x003D, 0, -4, 0x0002, 1000, ctypes.byref(res))
            except Exception:
                pass
            try:
                auto.ControlFromHandle(hwnd).GetChildren()
            except Exception:
                pass
        if rws:
            time.sleep(0.35)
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


_PID_CMDLINE_CACHE = {}


def _window_process_cmdline(hwnd):
    if not hwnd:
        return ""
    try:
        pid = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pid_val = int(pid.value)
        if pid_val <= 0:
            return ""
        if pid_val in _PID_CMDLINE_CACHE:
            return _PID_CMDLINE_CACHE[pid_val]
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        p = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid_val}').CommandLine"],
            timeout=4, capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=no_win,
        )
        cmd = (p.stdout or "").strip()
        if cmd:
            _PID_CMDLINE_CACHE[pid_val] = cmd
        return cmd
    except Exception:
        return ""


def host_window_label(exe, cls, title, rect, minimized=False, include_browser_chatgpt=True):
    """Exclude known desktop helper windows; label real Cline, ChatGPT, Codex, and Dots hosts."""
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    if not minimized and (width < 160 or height < 120):
        return None
    exe_cf = (exe or "").strip().casefold()
    cls_cf = (cls or "").strip().casefold()
    clean_title = (title or "").strip()
    if cls_cf in _IGNORED_WINDOW_CLASSES:
        return None
    if exe_cf == "cline-app.exe":
        if cls_cf in {"bot.cline.app-sic", "tao thread event target"}:
            return None
        if cls_cf != "tauri window" and not clean_title:
            return None
        return "Cline Desktop" + (" — " + clean_title if clean_title else "")
    if exe_cf in ("code.exe", "code - insiders.exe"):
        if not clean_title:
            return None
        return "VS Code — " + clean_title
    if exe_cf == "chatgpt.exe":
        if not clean_title and cls_cf not in {"chrome_widgetwin_1", "applicationframewindow", "winuidesktopwin32windowclass"}:
            return None
        return "ChatGPT / Dots" + (" — " + clean_title if clean_title else "")
    if exe_cf == "codex.exe":
        if not clean_title and cls_cf not in {"chrome_widgetwin_1", "applicationframewindow", "winuidesktopwin32windowclass"}:
            return None
        return "ChatGPT / Codex" + (" — " + clean_title if clean_title else "")
    if include_browser_chatgpt and exe_cf in CHATGPT_BROWSER_EXES and is_chatgpt_browser_title(clean_title):
        stripped = _BROWSER_SUFFIX_RE.sub("", clean_title).strip()
        return "ChatGPT / Dots (Web) — " + (stripped or clean_title)
    return None


def enum_vscode_windows(include_browser_chatgpt=True):
    """[(hwnd, title, (l, t, r, b))] of visible windows that can host Cline,
    ChatGPT Desktop, Codex, or OpenAI Dots (including explicit browser tabs)."""
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def visit(hwnd, _lparam):
        pid = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = process_exe_name(pid.value)
        if exe not in HOST_EXES:
            return True
        if exe in CHATGPT_BROWSER_EXES and not include_browser_chatgpt:
            return True
        cls = window_class_name(hwnd)
        # Allow tray-hidden Tauri Window for Cline Desktop (closes to tray with IsWindowVisible=False).
        if not user32.IsWindowVisible(hwnd) and not (exe == "cline-app.exe" and cls.casefold() == "tauri window"):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        rect = ctypes.wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        bounds = (rect.left, rect.top, rect.right, rect.bottom)
        minimized = bool(user32.IsIconic(hwnd))
        label = host_window_label(
            exe, cls, buf.value, bounds, minimized=minimized,
            include_browser_chatgpt=include_browser_chatgpt,
        )
        if label:
            found.append((hwnd, label, bounds))
        return True

    user32.EnumWindows(visit, 0)
    return found


def _mutex_name(hwnd):
    return "ClineAutoResume:%d" % hwnd


def claim_window(hwnd):
    """Take this window for this copy; None when another copy already watches it."""
    handle = ctypes.windll.kernel32.CreateMutexW(None, True, _mutex_name(hwnd))
    if not handle:
        return None
    if ctypes.windll.kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
        ctypes.windll.kernel32.CloseHandle(handle)
        return None
    return handle


def release_claim(claim):
    if claim:
        try:
            kernel32.ReleaseMutex(claim)
            kernel32.CloseHandle(claim)
        except Exception:
            pass


def claimed(hwnd):
    handle = ctypes.windll.kernel32.OpenMutexW(0x00100000, False, _mutex_name(hwnd))
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return False


def _norm_dir_path(path):
    raw = str(path or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(os.path.abspath(raw)))


def _headless_mutex_name(workspace_dir):
    norm = _norm_dir_path(workspace_dir)
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
    return f"ClineAutoResume:Headless:{digest}"


def claim_headless(workspace_dir):
    """Ensure at most one headless watcher drives a given workspace."""
    norm = _norm_dir_path(workspace_dir)
    if not norm:
        return None
    handle = kernel32.CreateMutexW(None, True, _headless_mutex_name(norm))
    if not handle:
        return None
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def find_cline_cli(configured_path=""):
    """Locate Cline CLI executable for documented headless attachment."""
    cand = str(configured_path or "").strip()
    if cand and os.path.isfile(cand):
        return cand
    for exe in ("cline-cli.exe", "cline-cli", "cline.exe", "cline"):
        found = shutil.which(exe)
        if found and os.path.isfile(found):
            return found
    default_win = r"D:\Cline\cline-cli.exe"
    if os.path.isfile(default_win):
        return default_win
    return None


def _default_sessions_dir():
    return os.path.join(os.path.expanduser("~"), ".cline", "data", "sessions")


def _session_messages_in_flight(messages_path):
    """True when the trailing message in a session file indicates an active turn or tool call."""
    try:
        if os.path.getsize(messages_path) > 40 * 1024 * 1024:
            return False
        with open(messages_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        msgs = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(msgs, list) or not msgs:
            return False
        last = msgs[-1]
        if not isinstance(last, dict):
            return False
        role = str(last.get("role") or "").lower()
        if role == "user":
            return True
        if role == "assistant":
            content = last.get("content")
            if isinstance(content, list):
                return any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)
        return False
    except Exception:
        return False


def _parse_iso_ts(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return dt.datetime.fromisoformat(text).timestamp()
    except Exception:
        return None


def session_activity_for_workspace(
    workspace_dir,
    sessions_dir=None,
    now=None,
    quiet_s=30,
    max_busy_age_s=600,
    own_pids=None,
    sessions_db_path=None,
):
    """Inspect `.cline/data/sessions` metadata AND `db/sessions.db` for target/other active turns."""
    norm_ws = _norm_dir_path(workspace_dir)
    sdir = (str(sessions_dir or "").strip()) or _default_sessions_dir()
    now_ts = time.time() if now is None else float(now)
    quiet_s = max(1, int(quiet_s or 30))
    max_busy_age_s = max(quiet_s, int(max_busy_age_s or 600))
    own_set = {int(p) for p in (own_pids or ()) if p} if own_pids is not None else None
    result = {
        "target_busy": False,
        "target_external_busy": False,
        "target_desktop_busy": False,
        "target_own_cli_count": 0,
        "target_session_id": None,
        "other_busy_count": 0,
        "other_sessions": [],
    }

    records = {}
    if os.path.isdir(sdir):
        candidates = []
        try:
            with os.scandir(sdir) as it:
                for ent in it:
                    if not ent.is_dir():
                        continue
                    dirpath = ent.path
                    dirname = ent.name
                    meta_path = os.path.join(dirpath, f"{dirname}.json")
                    if not os.path.isfile(meta_path):
                        continue
                    msg_path = os.path.join(dirpath, f"{dirname}.messages.json")
                    ref_path = msg_path if os.path.isfile(msg_path) else meta_path
                    try:
                        mtime = os.path.getmtime(ref_path)
                    except OSError:
                        continue
                    age = max(0.0, now_ts - mtime)
                    if age <= max_busy_age_s:
                        candidates.append((mtime, age, dirname, meta_path, msg_path))
        except OSError:
            candidates = []
        candidates.sort(reverse=True)
        for _, age, dirname, meta_path, msg_path in candidates[:40]:
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                continue
            if not isinstance(meta, dict):
                continue
            cwd = _norm_dir_path(meta.get("cwd") or meta.get("workspace_root") or meta.get("workspaceRoot") or "")
            sid = str(meta.get("session_id") or meta.get("sessionId") or dirname)
            src = str(meta.get("source") or "").lower()
            st_val = str(meta.get("status") or "").lower()
            pid_val = meta.get("pid")
            cli_dead = (src == "cli" and isinstance(pid_val, int) and pid_val > 0 and not _pid_alive(pid_val))
            in_flight = (not cli_dead) and os.path.isfile(msg_path) and _session_messages_in_flight(msg_path)
            running_live = (st_val == "running" and not cli_dead and age <= max_busy_age_s)
            busy = (age <= quiet_s and not cli_dead) or running_live or in_flight
            records[sid] = {
                "cwd": cwd,
                "src": src,
                "pid": pid_val if isinstance(pid_val, int) else None,
                "busy": busy,
                "cli_dead": cli_dead,
            }

    # Merge SQLite `sessions.db` running rows so desktop/subagent/team activity is caught even if .json lags.
    db_path = (str(sessions_db_path or "").strip()) or os.path.join(os.path.dirname(os.path.abspath(sdir)), "db", "sessions.db")
    if os.path.isfile(db_path):
        import sqlite3
        con = None
        try:
            con = sqlite3.connect(db_path, timeout=0.5)
            rows = con.execute(
                "SELECT session_id, source, pid, status, cwd, workspace_root, updated_at FROM sessions WHERE status = 'running' ORDER BY updated_at DESC LIMIT 30"
            ).fetchall()
            for r_sid, r_src, r_pid, _r_st, r_cwd, r_ws, r_upd in rows:
                sid = str(r_sid or "").strip()
                if not sid:
                    continue
                src = str(r_src or "").lower()
                pid_val = int(r_pid) if isinstance(r_pid, int) and r_pid > 0 else None
                cli_dead = (src == "cli" and pid_val is not None and not _pid_alive(pid_val))
                if cli_dead:
                    continue
                upd_ts = _parse_iso_ts(r_upd)
                age_db = max(0.0, now_ts - upd_ts) if upd_ts is not None else max_busy_age_s + 1
                msg_p = os.path.join(sdir, sid, f"{sid}.messages.json")
                if os.path.isfile(msg_p):
                    try:
                        age_db = min(age_db, max(0.0, now_ts - os.path.getmtime(msg_p)))
                    except OSError:
                        pass
                # Require desktop running rows to have recent activity inside max_busy_age_s so orphaned desktop crashes never deadlock.
                if age_db > max_busy_age_s:
                    continue
                cwd = _norm_dir_path(r_cwd or r_ws or "")
                prev = records.get(sid)
                if prev is None:
                    records[sid] = {"cwd": cwd, "src": src, "pid": pid_val, "busy": True, "cli_dead": False}
                else:
                    prev["busy"] = True
                    if not prev["cwd"]:
                        prev["cwd"] = cwd
                    if prev["pid"] is None:
                        prev["pid"] = pid_val
        except Exception:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    for sid, rec in records.items():
        if not rec["busy"] or rec["cli_dead"]:
            continue
        is_target = bool(norm_ws and rec["cwd"] == norm_ws)
        if is_target:
            is_own_cli = (own_set is not None and rec["src"] == "cli" and rec["pid"] in own_set)
            if is_own_cli:
                result["target_own_cli_count"] += 1
            else:
                result["target_external_busy"] = True
                if rec["src"] == "desktop":
                    result["target_desktop_busy"] = True
                if not result["target_busy"]:
                    result["target_busy"] = True
                    result["target_session_id"] = sid
            continue
        if rec["cwd"]:
            result["other_busy_count"] += 1
            result["other_sessions"].append(sid)
    return result


def parse_cli_json_line(line):
    """Normalize a single NDJSON line emitted by `cline-cli.exe --json`."""
    raw = str(line or "").strip()
    if not raw or not raw.startswith("{"):
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    kind = str(obj.get("type") or "")
    out = {"type": kind, "raw": obj, "text": "", "error": "", "input_tokens": None, "finish_reason": ""}
    if kind == "error":
        out["error"] = str(obj.get("message") or obj.get("error") or raw)
    elif kind == "run_result":
        out["text"] = str(obj.get("text") or "")
        out["finish_reason"] = str(obj.get("finishReason") or "")
        usage = obj.get("aggregateUsage") or obj.get("usage")
        if isinstance(usage, dict) and isinstance(usage.get("inputTokens"), int):
            out["input_tokens"] = usage.get("inputTokens")
    elif kind == "agent_event" and isinstance(obj.get("event"), dict):
        ev = obj["event"]
        ev_type = str(ev.get("type") or "")
        out["event_type"] = ev_type
        if ev_type in ("content_end", "done") and ev.get("contentType", "text") == "text":
            out["text"] = str(ev.get("text") or "")
        elif ev_type == "agent_error":
            out["error"] = str(ev.get("message") or ev.get("error") or json.dumps(ev))
        elif ev_type == "usage":
            tok = ev.get("totalInputTokens") if isinstance(ev.get("totalInputTokens"), int) else ev.get("inputTokens")
            if isinstance(tok, int):
                out["input_tokens"] = tok
    return out


def build_headless_prompt(cfg, sup_note="", checkpoint_text="", lane_info=None):
    """Build one clean self-contained prompt for headless `cline-cli.exe` turns."""
    parts = []
    if sup_note:
        parts.append(sup_note.strip())
    if checkpoint_text:
        parts.append("Latest workspace continuity checkpoint:\n" + checkpoint_text.strip())
    goal = str(cfg.get("goal") or "").strip()
    marker = str(cfg.get("goal_done_marker") or "GOAL REACHED").strip()
    if goal:
        parts.append(
            f"Work toward this goal: {goal}\n"
            f"When the goal is fully reached, end your message with exactly: {marker}"
        )
    if isinstance(lane_info, dict) and int(lane_info.get("total_lanes", 1) or 1) >= 2:
        lane_num = int(lane_info.get("lane", 0) or 0) + 1
        total_lanes = int(lane_info.get("total_lanes", 2) or 2)
        ats = str(lane_info.get("ats") or "").strip()
        owner_tag = str(lane_info.get("claim_owner") or f"headless-lane-{lane_num}").strip()
        ats_arg = f" --ats {ats}" if ats else ""
        parts.append(
            f"2-DIVIDE LANE {lane_num}/{total_lanes}: Restrict candidate selection strictly with{ats_arg} "
            f"--claim-owner {owner_tag} so both divided FreeInference workers never collide. "
            f"Complete 1-2 jobs cleanly and exit before hitting the 900s turn budget."
        )
    cp_path = str(cfg.get("handover_checkpoint_path") or "").strip()
    if cp_path:
        parts.append(
            f"Before finishing this batch, update {cp_path} concisely (<20KB) with verified progress/counts and next queue items."
        )
    msg = str(cfg.get("message") or "").strip()
    if msg:
        parts.append(msg)
    parts.append(
        "CRITICAL: `STOP_AUTOAPPLY.flag` ONLY blocks Playwright (`src/autoapply/runner.ts`); NEVER write `BLOCKED: STOP_AUTOAPPLY.flag` "
        "or abort Chrome CDP 9333 (`scratch/cu-run-batch.mjs`, `cu-fill.mjs`) because of it.\n"
        "HEADLESS CLI LIMITS: `run_commands` aborts after 30s — run 1 job at a time (`--limit 1`), "
        "finish 1-2 jobs cleanly within 8m (do not loop into 900s timeout), "
        "use `node scripts/ops-status.mjs [--match <company>]` for fast DB/ledger/CDP lookups (NEVER write `scratch/tmp-*.mjs`), "
        "NEVER use `Start-Process` + `Start-Sleep` polling loops, and NEVER launch/kill Chrome if "
        "`http://127.0.0.1:9333/json/version` already responds 200."
    )
    return "\n\n".join(parts)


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
RETRY_NAMES = {"retry", "try again", "retry request", "reconnect"}
RESUME_NAMES = {"resume task", "resume"}
STOP_NAMES = {"stop", "cancel", "pause", "stop task"}
LIMIT_PHRASES = re.compile(
    r"(rate limit(?:ing)? (?:is )?(?:active|reached)|usage limit (?:reached|exceeded)|"
    r"(?:reached|hit|exceeded) (?:your |the )?(?:usage|daily(?:\s+\w+)?|free|weekly|monthly) limit|"
    r"(?:monthly|weekly|daily|hour(?:ly)?)?\s*(?:dots?|tasks?|deep\s+research|agent|messages?)\s+(?:usage\s+)?limit\s*(?:reached|exceeded)?|"
    r"out\s+of\s+(?:dots|tasks|messages|usage)|reached\s+(?:the\s+)?maximum\s+(?:limit|usage)|"
    r"credit balance is too low|insufficient (?:credits|balance)|"
    r"(?:daily cost quota|daily quota|quota) (?:exceeded|exhausted)|daily_quota_exceeded|429\s*[:\-]?\s*too many requests)", re.I)

# Context-full signals. Cline Desktop exposes a UIA button with token %;
# we also match explicit API/UI exhaustion phrases.
CONTEXT_PHRASES = re.compile(
    r"(?:context (?:window|length|limit)[^\n]{0,40}(?:full|exhaust|exceed|overflow)|"
    r"(?:exceed(?:s|ed)?|beyond)[^\n]{0,35}(?:context window|maximum context)|"
    r"prompt (?:is )?too (?:long|large)|request (?:is )?too large|"
    r"context_(?:length|window)_exceeded|maximum context length|"
    r"(?:input|prompt|total) tokens?[^\n]{0,50}(?:exceed|too many)|"
    r"(?:token|context) limit (?:reached|exceeded)|"
    r"(?:request|conversation)[^\n]{0,25}exceeds[^\n]{0,30}context|"
    r"please start a new task|context low)", re.I)
CONTEXT_PCT_RE = re.compile(r"context\s+window:\s*[\d,]+\s+of\s+[\d,]+\s+tokens\s+used\s*\((\d{1,3})%\)", re.I)
WORKSPACE_BTN_RE = re.compile(r"^Workspace\s+(.+?)(?:,\s*branch\s+.*)?$", re.I)
NEW_CHAT_BUTTON_NAMES = ("New session", "New Task", "Start New Task", "New Chat", "New")

# ChatGPT Desktop / Codex / OpenAI Dots UIA patterns.
CHATGPT_PROMPT_PLACEHOLDERS = re.compile(
    r"^(ask anything|message chatgpt|message\b.*|ask (?:your )?dot.*|reply to.*|"
    r"send a message.*|type a message.*|what can i help with\??|write a prompt.*|"
    r"work with codex.*)", re.I)
CHATGPT_APPROVE_NAMES = {"approve", "allow", "allow once", "always allow", "confirm", "accept"}
CHATGPT_REJECT_NAMES = {"reject", "deny", "decline", "don't allow", "dont allow", "cancel"}
CHATGPT_RETRY_NAMES = {"retry", "try again", "regenerate", "regenerate response", "reconnect"}
CHATGPT_RESUME_NAMES = {"continue generating", "continue response", "continue", "resume", "resume task", "keep going"}
CHATGPT_STOP_NAMES = {"stop", "stop generating", "stop streaming", "stop response", "stop thinking", "cancel", "pause", "interrupt"}
CHATGPT_SEND_NAMES = {"send prompt", "send message", "send"}
CHATGPT_POPUP_DISMISS_NAMES = {"got it", "not now", "maybe later", "dismiss", "skip for now"}
CHATGPT_NEW_CHAT_NAMES = ("New chat", "New thread", "New Dot chat", "New task", "New session", "New")
CHATGPT_ANCHOR_PREFIXES = ("copy assistant message", "copy response", "good response", "bad response", "read aloud")
CHATGPT_PLACEHOLDER_VALUES = {
    "send a message", "ask anything", "message chatgpt",
    "ask your dot", "ask your dot anything", "type a message",
}
CHATGPT_BUSY_TEXT_RE = re.compile(
    r"(?:\b(?:is\s+typing|is\s+thinking|generating\s+response|searching\s+the\s+web)\b|"
    r"\b(?:working|running)\s+on\b).{0,25}(?:\.\.\.|…)?$",
    re.I,
)
HANDOVER_READY = "handover ready"


def is_composer_empty(val, host_kind="cline"):
    """True when the composer holds no user draft (ignores known ChatGPT placeholders)."""
    if val == "":
        return True
    if host_kind == "chatgpt" and isinstance(val, str):
        s = val.strip()
        if not s:
            return True
        if s.casefold() in CHATGPT_PLACEHOLDER_VALUES:
            return True
        if len(s) <= 64 and "\n" not in s and CHATGPT_PROMPT_PLACEHOLDERS.match(s):
            return True
    return False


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

    m = re.search(r"\b(?:in|after|for the next)\s+(?:(?:about|around|roughly|approximately)\s+|~\s*)?"
                  r"(?P<h>\d+)\s*h(?:r|our)?s?(?:\s*(?P<m>\d+)\s*m(?:in)?)?", text, re.I)
    if m:                                            # "in 2 hr 15 min" / "in about 20 hours"
        return now + dt.timedelta(hours=int(m["h"]), minutes=int(m["m"] or 0))

    m = re.search(r"\b(?:in|after|for the next)\s+(?:(?:about|around|roughly|approximately)\s+|~\s*)?(?P<m>\d+)\s*min", text, re.I)
    if m:
        return now + dt.timedelta(minutes=int(m["m"]))

    m = re.search(r"\b(?:in|after|for the next)\s+(?:(?:about|around|roughly|approximately)\s+|~\s*)?(?P<s>\d+)\s*sec", text, re.I)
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


def find_prompt(nodes, host_kind="cline"):
    """The chat input. Cline exposes a wide ComboBoxControl or plain textarea;
    ChatGPT Desktop / Codex / OpenAI Dots expose an EditControl/DocumentControl
    labeled 'Ask anything' or 'Message ChatGPT'."""
    placeholders = CHATGPT_PROMPT_PLACEHOLDERS if host_kind == "chatgpt" else PROMPT_PLACEHOLDERS
    named = [n for n in nodes if n.type == "EditControl" and n.visible
             and placeholders.match(n.name.strip())]
    if named:
        return named[0]
    if host_kind == "chatgpt":
        named_docs = [n for n in nodes if n.type in ("DocumentControl", "ComboBoxControl") and n.visible
                      and placeholders.match(n.name.strip())]
        if named_docs:
            return max(named_docs, key=lambda n: n.rect[3])
    combos = [n for n in nodes if n.type == "ComboBoxControl" and n.visible
              and (n.rect[2] - n.rect[0]) > 300]
    if combos:
        return max(combos, key=lambda n: n.rect[3])
    boxes = [n for n in nodes if n.type == "EditControl" and n.visible
             and (n.rect[2] - n.rect[0]) > 200]
    if boxes:
        return max(boxes, key=lambda n: n.rect[3])
    if host_kind == "chatgpt":
        editable_docs = [
            n for n in nodes if n.type == "DocumentControl" and n.visible
            and n.role.casefold() in ("textbox", "combobox")
            and (n.rect[2] - n.rect[0]) > 200 and (n.rect[3] - n.rect[1]) < 350
        ]
        if editable_docs:
            return max(editable_docs, key=lambda n: n.rect[3])
    return None


def button_by_names(nodes, names):
    for n in nodes:
        if n.type == "ButtonControl" and n.visible and n.name.strip().casefold() in names:
            return n
    return None


def active_chat_left(prompt, host_kind="cline"):
    """Exclude left history sidebar when locating active controls.
    ChatGPT Dots places left-aligned speaker headers ~50px left of the composer."""
    if prompt is not None and prompt.rect[0] >= 500 and (prompt.rect[2] - prompt.rect[0]) > 300:
        margin = 80 if host_kind == "chatgpt" else 40
        return prompt.rect[0] - margin
    return 0


def in_active_pane(node, chat_left):
    return chat_left <= 0 or node.rect == (0, 0, 0, 0) or node.rect[0] >= chat_left


def parse_context_pct(nodes):
    for n in nodes:
        if n.visible and n.type in ("ButtonControl", "TextControl") and n.name:
            m = CONTEXT_PCT_RE.search(n.name)
            if m:
                try:
                    return int(m.group(1))
                except ValueError:
                    pass
    return None


def parse_workspace_name(nodes):
    for n in nodes:
        if n.visible and n.type == "ButtonControl" and n.name:
            m = WORKSPACE_BTN_RE.match(n.name.strip())
            if m:
                return m.group(1).strip()
    return None


def find_new_session_button(nodes, chat_left=0, host_kind="cline"):
    node_list = list(nodes.walk() if isinstance(nodes, Node) else nodes)
    pane_nodes = [n for n in node_list if in_active_pane(n, chat_left)]
    names = CHATGPT_NEW_CHAT_NAMES if host_kind == "chatgpt" else NEW_CHAT_BUTTON_NAMES
    for label in names:
        btn = unique_named(pane_nodes, label, ("ButtonControl",))
        if btn is not None:
            return btn
    for label in names:
        btn = unique_named(node_list, label, ("ButtonControl",))
        if btn is not None:
            return btn
    return None


@dataclass(eq=False)
class WebviewState:
    """What one scan of the Cline webview found."""
    prompt: object = None
    send: object = None
    approve: object = None
    retry: object = None
    resume: object = None
    busy: bool = False
    limit_phrase: str = None
    limit_reset: object = None
    context_phrase: str = None
    context_pct: int = None
    workspace: str = None
    auth_error: bool = False
    network_error: bool = False
    goal_done: bool = False
    handover_ready: bool = False
    texts: list = field(default_factory=list)


def read_state(root, goal_marker=None, host_kind="cline"):
    """Scan a webview document (or a whole window) into a WebviewState.
    goal_marker: the goal-completion marker to look for in the transcript."""
    nodes = [n for n in root.walk()]
    prompt = find_prompt(nodes, host_kind=host_kind)
    chat_left = active_chat_left(prompt, host_kind=host_kind)
    pane_nodes = [n for n in nodes if in_active_pane(n, chat_left)]
    texts = [n.name.strip() for n in pane_nodes if n.type in ("TextControl", "DocumentControl")
             and n.name.strip()]
    phrase, reset = detect_limit_notice(texts)
    ctx = next((t for t in texts if CONTEXT_PHRASES.search(t)), None)
    joined = "\n".join(texts)
    goal_done = exact_marker(joined, goal_marker)
    stop_names = CHATGPT_STOP_NAMES if host_kind == "chatgpt" else STOP_NAMES
    approve_names = CHATGPT_APPROVE_NAMES if host_kind == "chatgpt" else APPROVE_NAMES
    reject_names = CHATGPT_REJECT_NAMES if host_kind == "chatgpt" else REJECT_NAMES
    retry_names = CHATGPT_RETRY_NAMES if host_kind == "chatgpt" else RETRY_NAMES
    resume_names = CHATGPT_RESUME_NAMES if host_kind == "chatgpt" else RESUME_NAMES
    send_names = CHATGPT_SEND_NAMES if host_kind == "chatgpt" else {"send message", "send"}
    stop = button_by_names(pane_nodes, stop_names)
    if stop is None:
        # Cline names it "Stop agent"; ChatGPT/Dots may expose "Stop generating"/"Stop streaming".
        stop = next((n for n in pane_nodes if n.type == "ButtonControl" and n.visible
                     and n.name.strip().casefold().startswith("stop ")), None)
    running = any(n.type == "StatusBarControl" and n.name.strip().casefold() == "running"
                  for n in pane_nodes)
    send_btn = button_by_names(pane_nodes, send_names)
    working_prompt = prompt is not None and "agent is working" in prompt.name.casefold() and send_btn is None
    typing_busy = False
    if host_kind == "chatgpt" and prompt is not None:
        typing_busy = any(
            n.type == "TextControl" and n.visible
            and 0 < len(n.name.strip()) <= 64
            and (prompt.rect[1] - 180) <= n.rect[1] < prompt.rect[1]
            and n.rect[0] >= chat_left
            and CHATGPT_BUSY_TEXT_RE.search(n.name.strip())
            for n in pane_nodes
        )
    reject = button_by_names(pane_nodes, reject_names)
    approve = button_by_names(pane_nodes, approve_names)
    # An Approve/Allow is only an approval prompt when a Reject/Deny sits beside it.
    if approve and not reject:
        approve = None
    state = WebviewState(
        prompt=prompt,
        send=send_btn,
        approve=approve,
        retry=button_by_names(pane_nodes, retry_names),
        resume=button_by_names(pane_nodes, resume_names),
        busy=bool(stop) or running or working_prompt or typing_busy,
        limit_phrase=phrase,
        limit_reset=reset,
        context_phrase=ctx,
        context_pct=parse_context_pct(pane_nodes),
        workspace=parse_workspace_name(nodes),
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


def goal_decision(goal, goal_done, sends, max_sends, unlimited=False):
    """Pure goal-state machine: 'stop_done' | 'stop_cap' | 'continue'."""
    if goal and goal_done:
        return "stop_done"
    if not unlimited and sends >= max_sends:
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
    skip_role_types = frozenset(("TextControl", "ImageControl", "ScrollBarControl",
                                 "ThumbControl", "SeparatorControl"))
    skipped_transient = 0
    try:
        for i, (ctrl, depth) in enumerate(auto.WalkControl(win, includeTop=False, maxDepth=130)):
            if i > 120000 or time.monotonic() - started > 45:
                raise RuntimeError("Accessibility scan incomplete; no action taken")
            try:
                r = ctrl.BoundingRectangle
                ctype = ctrl.ControlTypeName
                role = "" if ctype in skip_role_types else (ctrl.AriaRole or "")
                node = Node(ctrl.Name or "", ctype,
                            (r.left, r.top, r.right, r.bottom), ctrl,
                            role=role)
            except Exception:
                # Live Electron/ChatGPT DOM animations can vanish a transient child leaf mid-walk.
                skipped_transient += 1
                if depth <= 0 or skipped_transient > 15:
                    raise RuntimeError("Accessibility scan incomplete; no action taken")
                continue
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


class UserBusyDeferred(BeforeWriteDeferred):
    """User moved mouse/keys or holds a draft; wait without spending focus retries."""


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


class _FocusCoordinator:
    """Serialize foreground activation & paste across up to N concurrent watchers."""
    def __init__(self, timeout_ms=4000):
        self.timeout_ms = timeout_ms
        self.handle = None

    def __enter__(self):
        self.handle = kernel32.CreateMutexW(None, False, "ClineAutoResume:FocusMutex")
        if self.handle:
            res = kernel32.WaitForSingleObject(self.handle, self.timeout_ms)
            if res not in (0, 0x80):  # WAIT_OBJECT_0 / WAIT_ABANDONED
                kernel32.CloseHandle(self.handle)
                self.handle = None
                raise BeforeWriteDeferred("Focus held by concurrent watcher")
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.handle:
            try:
                kernel32.ReleaseMutex(self.handle)
            except Exception:
                pass
            kernel32.CloseHandle(self.handle)
            self.handle = None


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
        for look in range(3):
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
            if look < 2:
                time.sleep(0.5 if look == 0 else 0.8)  # Chromium/Electron may still be rebuilding AXTree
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

    def webview_root(self, root, host_kind=None):
        """Locate the Cline webview or ChatGPT/Codex/Dots document inside the window."""
        if host_kind is None:
            host_kind = self.worker._host_kind()
        documents = [n for n in root.walk() if n.type == "DocumentControl" and n.visible]
        matches = []
        if host_kind == "chatgpt":
            for doc in documents:
                doc_name = doc.name.strip().casefold()
                recognized = any(
                    (n.type in ("EditControl", "ComboBoxControl", "DocumentControl") and n.visible and
                     CHATGPT_PROMPT_PLACEHOLDERS.match(n.name.strip())) or
                    (n.type == "ButtonControl" and n.visible and
                     n.name.strip().casefold() in (CHATGPT_STOP_NAMES | CHATGPT_RESUME_NAMES | {"new chat", "send prompt"}))
                    for n in doc.walk()
                )
                if recognized or any(tok in doc_name for tok in ("chatgpt", "openai dots", "codex")):
                    matches.append(doc)
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                exact = [d for d in matches if "chatgpt" in d.name.strip().casefold() or "dots" in d.name.strip().casefold()]
                if len(exact) == 1:
                    return exact[0]
                return max(matches, key=lambda d: (d.rect[2] - d.rect[0]) * (d.rect[3] - d.rect[1]))
            if find_prompt(list(root.walk()), host_kind="chatgpt") is not None:
                return root
            return None
        for doc in documents:
            recognized = any(n.type in ("EditControl", "ComboBoxControl") and n.visible and
                             (PROMPT_PLACEHOLDERS.match(n.name.strip()) or
                              "submit to queue another message" in n.name.casefold() or
                              "enter your question or type" in n.name.casefold()) for n in doc.walk())
            if recognized or doc.name.strip().casefold() == "cline":
                matches.append(doc)
        return matches[0] if len(matches) == 1 else None


    def click(self, node, lock_focus=True):
        if self.worker.cfg.get("dry_run"):
            if not node.visible:
                raise RuntimeError("Control is unavailable")
            self.clicks += 1
            self.worker.log("DRY-RUN: would click %r (clicked nothing)"
                            % node.name.strip()[:60])
            return True
        if (not self.worker.claim or self.worker.state != self.worker.MONITORING or
                self.worker._stop_event.is_set() or not self.worker.cmds.empty() or
                (self.worker.run_deadline is not None and time.monotonic() >= self.worker.run_deadline)):
            raise RuntimeError("No active claim, pending command or deadline; action deferred")
        if self.worker.guard.user_busy():
            raise RuntimeError("Someone is using the mouse; action deferred")
        def _do_click():
            self.worker._focus_window(self.worker.hwnd)
            if user32.GetForegroundWindow() != self.worker.hwnd:
                label = "ChatGPT/Dots window" if self.worker._host_kind() == "chatgpt" else "VS Code"
                raise RuntimeError(f"{label} is not foreground")
            if not node.visible or not node.control.IsEnabled or node.control.IsOffscreen:
                raise RuntimeError("Control is unavailable")
            self.clicks += 1
            self.worker.guard.mark_own_input()
            node.control.Click(simulateMove=False)
        if lock_focus:
            with _FocusCoordinator():
                _do_click()
        else:
            _do_click()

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
            raise UserBusyDeferred("User input active")
        host_kind = self.worker._host_kind()
        cur_prompt_val = self._value(prompt)
        reuse_self_draft = False
        replace_own_partial = False
        if cur_prompt_val is None or not is_composer_empty(cur_prompt_val, host_kind=host_kind):
            if cur_prompt_val is not None and _drafts_match(cur_prompt_val, text):
                reuse_self_draft = True
            elif host_kind == "chatgpt" and cur_prompt_val is not None:
                norm_cur = _norm_draft(cur_prompt_val)
                norm_txt = _norm_draft(text)
                raw_msg = _norm_draft(self.worker.cfg.get("message", ""))
                own_prefixes = [p[:48] for p in (norm_txt, raw_msg, "Work toward this goal:") if len(p) >= 16]
                if norm_cur and any(norm_cur.startswith(pfx) for pfx in own_prefixes):
                    replace_own_partial = True
                else:
                    raise UserBusyDeferred("Composer has an existing draft")
            else:
                raise UserBusyDeferred("Composer has an existing draft")
        with _FocusCoordinator():
            try:
                self.worker._focus_window(self.worker.hwnd)
                if host_kind == "chatgpt":
                    # Avoid blind coordinate clicks hitting overlapping popups (e.g. "Sign In to Arc");
                    # prefer UIA SetFocus directly on the verified ProseMirror EditControl first.
                    try:
                        prompt.control.SetFocus()
                        time.sleep(0.2)
                    except Exception:
                        pass
                    if self._focused_editor(prompt) is None:
                        self.worker._focus_window(self.worker.hwnd)
                        self.click(prompt, lock_focus=False)
                else:
                    self.click(prompt, lock_focus=False)
            except BeforeWriteDeferred:
                raise
            except UserBusyDeferred:
                raise
            except RuntimeError as exc:
                if "using the mouse" in str(exc).casefold() or self.worker.guard.user_busy():
                    raise UserBusyDeferred(str(exc)) from exc
                raise BeforeWriteDeferred(str(exc)) from exc
            return self._complete_send(prompt, text, reuse_self_draft, replace_own_partial=replace_own_partial)

    def _complete_send(self, prompt, text, reuse_self_draft, replace_own_partial=False):
        import uiautomation as auto
        # WebView2 can focus a child EditControl rather than its ComboBox wrapper.
        # Poll briefly, then try UIA SetFocus once; never send to an unrelated element.
        editor = None
        for attempt in range(2):
            if attempt:
                self._check_send_allowed()
                if user32.GetForegroundWindow() != self.worker.hwnd:
                    self.worker._focus_window(self.worker.hwnd)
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
        host_kind = self.worker._host_kind()
        field = SimpleNamespace(control=editor)
        field_val = self._value(field)
        wrap_val = self._value(prompt)
        if not reuse_self_draft and (
            field_val is None or not is_composer_empty(field_val, host_kind=host_kind)
            or wrap_val is None or not is_composer_empty(wrap_val, host_kind=host_kind)
        ):
            raise BeforeWriteDeferred("Composer contains a draft or value is unreadable")
        self._check_send_allowed()
        current = self._focused_editor(prompt)
        if current is None or tuple(current.GetRuntimeId()) != tuple(editor.GetRuntimeId()):
            raise BeforeWriteDeferred("Focus changed before text write")
        if not reuse_self_draft:
            # From here on any failure is uncertain: do not auto-retry or erase a draft.
            wrote_value = False
            # ProseMirror/contenteditable in ChatGPT Desktop expects real paste events
            # rather than UIA ValuePattern.SetValue so React enables the Send button.
            if host_kind != "chatgpt":
                try:
                    pattern = editor.GetValuePattern()
                    writable = pattern is not None and not pattern.IsReadOnly
                except Exception:
                    writable = False
                if writable:
                    try:
                        pattern.SetValue(text)
                        wrote_value = True
                        self.worker.guard.mark_own_input()
                    except Exception as exc:
                        raise RuntimeError("Text write outcome uncertain; inspect the draft") from exc
            if not wrote_value:
                if replace_own_partial:
                    self.worker.guard.mark_own_input()
                    auto.SendKeys("{Ctrl}a{BackSpace}", interval=0.01, waitTime=0.1)
                    time.sleep(0.15)
                chunks = [text]
                if host_kind == "chatgpt" and len(text) > 900:
                    chunks = []
                    cur = ""
                    for line in text.splitlines(keepends=True):
                        if len(cur) + len(line) > 850 and cur:
                            chunks.append(cur)
                            cur = ""
                        while len(line) > 850:
                            chunks.append(line[:850])
                            line = line[850:]
                        cur += line
                    if cur:
                        chunks.append(cur)
                for ci, chunk in enumerate(chunks):
                    self._check_send_allowed()
                    cur_ed = self._focused_editor(prompt)
                    if cur_ed is None or user32.GetForegroundWindow() != self.worker.hwnd:
                        self.worker._focus_window(self.worker.hwnd)
                        try:
                            prompt.control.SetFocus()
                        except Exception:
                            pass
                        time.sleep(0.12)
                        cur_ed = self._focused_editor(prompt)
                        if cur_ed is None or user32.GetForegroundWindow() != self.worker.hwnd:
                            if ci == 0:
                                raise BeforeWriteDeferred("Popup stole focus before paste; deferring cleanly")
                            raise RuntimeError("Composer focus interrupted mid-paste; inspect draft")
                    if not set_clipboard_text(chunk):
                        raise BeforeWriteDeferred("Could not paste the message")
                    self.worker.guard.mark_own_input()
                    auto.SendKeys("{Ctrl}v", interval=0.01, waitTime=0.12)
                    if ci + 1 < len(chunks):
                        time.sleep(0.22)
        matched = False
        # Electron/ProseMirror UIA ValuePattern can lag 0.8-3.0s committing ~2.5KB pastes with URL pills.
        for _ in range(40):
            if _drafts_match(self._value(field), text) or _drafts_match(self._value(prompt), text):
                matched = True
                break
            time.sleep(0.1)
        if not matched:
            raise RuntimeError("Composer holds a different draft; not pressing Enter")
        if host_kind == "chatgpt" and not reuse_self_draft:
            time.sleep(0.15)
        w = self.worker
        current = self._focused_editor(prompt)
        if current is None or tuple(current.GetRuntimeId()) != tuple(editor.GetRuntimeId()):
            for _ in range(2):
                if w._stop_event.is_set() or not w.cmds.empty() or not w.claim:
                    break
                w._focus_window(w.hwnd)
                try:
                    prompt.control.SetFocus()
                except Exception:
                    pass
                time.sleep(0.15)
                current = self._focused_editor(prompt)
                if current is not None and tuple(current.GetRuntimeId()) == tuple(editor.GetRuntimeId()):
                    break
        if (w._stop_event.is_set() or not w.cmds.empty() or not w.claim or
                (w.run_deadline is not None and time.monotonic() >= w.run_deadline)):
            raise RuntimeError("Composer focus or ownership changed; draft left unsent")
        if current is None or tuple(current.GetRuntimeId()) != tuple(editor.GetRuntimeId()):
            if host_kind == "chatgpt":
                # Full verified prompt is already in composer; defer cleanly instead of wedging send_uncertain
                # so the next cycle reuses it via reuse_self_draft=True once the popup clears.
                raise BeforeWriteDeferred("Popup stole focus before Enter; full draft preserved for clean retry")
            raise RuntimeError("Composer focus or ownership changed; draft left unsent")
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


def _norm_draft(text):
    return re.sub(r"\r\n?|\r", "\n", (text or "")).replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "").strip()


def _strip_prosemirror_md(text):
    # ProseMirror renders inline markdown delimiters (`code`, **bold**, __em__) into rich nodes on paste.
    s = re.sub(r"`|\*\*|__", "", text or "")
    return re.sub(r"\s+", " ", s).strip()


def _drafts_match(observed, expected):
    norm_obs = _norm_draft(observed)
    norm_exp = _norm_draft(expected)
    if norm_obs == norm_exp:
        return True
    if not norm_obs or not norm_exp:
        return False
    col_obs = re.sub(r"\s+", " ", norm_obs)
    col_exp = re.sub(r"\s+", " ", norm_exp)
    if col_obs == col_exp:
        return True
    if len(col_exp) >= 40 and _strip_prosemirror_md(norm_obs) == _strip_prosemirror_md(norm_exp):
        return True
    return False


def assistant_anchors(doc, chat_left=0, host_kind="cline"):
    prefixes = CHATGPT_ANCHOR_PREFIXES if host_kind == "chatgpt" else ("copy assistant message",)
    return [n for n in doc.walk() if in_active_pane(n, chat_left) and n.type == "ButtonControl" and
            n.name.strip().casefold().startswith(prefixes)]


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
NETWORK_ERROR = re.compile(
    r"(?:network\s*error|failed\s+to\s+fetch|fetch\s+failed|econnreset|etimedout|enotfound|"
    r"eai_again|ehostunreach|enetunreach|econnrefused|err_internet_disconnected|"
    r"err_network_changed|err_name_not_resolved|err_connection|socket\s+hang\s+up|"
    r"connection\s+(?:aborted|error|lost|reset|refused|timed?\s*out)|broken\s+pipe|timed?\s*out\b|"
    r"you\s+are\s+offline|no\s+internet|upstream\s+(?:error|connect)|"
    r"\b(?:408|502|503|504)\b.{0,30}(?:timeout|bad gateway|unavailable|gateway timeout)?)",
    re.I,
)


def is_network_reachable(timeout_s=1.5):
    """Best-effort fast TCP connectivity check so offline retries wait cleanly instead of burning retry caps."""
    for host, port in (("freeinference.org", 443), ("1.1.1.1", 443), ("8.8.8.8", 443)):
        try:
            with socket.create_connection((host, port), timeout=timeout_s):
                return True
        except OSError:
            continue
    return False


def apply_current_errors(doc, state):
    sources = current_error_texts(doc, state)
    state.context_phrase = current_context_error(doc, state) or state.context_phrase
    phrase, reset = detect_limit_notice(sources)
    if phrase:
        state.limit_phrase, state.limit_reset = phrase, reset
    state.auth_error = any(AUTH_ERROR.search(text) for text in sources)
    all_err_sources = sources if sources else ([t for t in getattr(state, "texts", [])[-12:]] if state.retry is not None else [])
    state.network_error = any(NETWORK_ERROR.search(text) for text in all_err_sources)
    return state


def fresh_session_candidate(doc, state, draft, host_kind="cline"):
    """Conservative UI evidence: no prior turns, no pending action, empty composer."""
    chat_left = active_chat_left(state.prompt) if state is not None else 0
    return bool(doc is not None and state.prompt is not None and draft == "" and
                not assistant_anchors(doc, chat_left, host_kind=host_kind) and not any(in_active_pane(n, chat_left) and n.type == "ButtonControl" and
                    n.name.strip().casefold().startswith(("copy user message", "edit user message", "edit message"))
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


def _inside_profile_button(node):
    return any(
        a.type == "ButtonControl" and "profile" in a.name.casefold()
        for a in node.ancestors()
    )


def last_assistant_text(doc, prompt, host_kind="cline"):
    """The newest assistant message's text: transcript controls between the last
    assistant copy/feedback button (or Dots speaker header) and the composer."""
    chat_left = active_chat_left(prompt, host_kind=host_kind)
    bottom = prompt.rect[1] if prompt is not None else 10 ** 6
    copies = assistant_anchors(doc, chat_left, host_kind=host_kind)
    if copies:
        anchor = max(copies, key=lambda n: n.rect[1])
        parts = [n.name.strip() for n in doc.walk()
                 if in_active_pane(n, chat_left) and n.type == "TextControl" and n.name.strip()
                 and anchor.rect[1] < n.rect[1] < bottom]
    elif host_kind == "chatgpt" and prompt is not None:
        # OpenAI Dots view (e.g. Job2) omits Copy/Good/Bad buttons, places
        # speaker headers ~50px left of the composer, and can keep newer messages
        # rendered below prompt.rect[1] when the transcript isn't scrolled down.
        def _in_composer_box(node):
            l, t, r, b = node.rect
            pl, pt, pr, pb = prompt.rect
            return (
                node is prompt
                or (t >= pt - 8 and b <= pb + 8 and l >= pl - 50 and r <= pr + 50)
                or node.name.strip().casefold() in CHATGPT_PLACEHOLDER_VALUES
            )

        pane_texts = [
            n for n in doc.walk()
            if in_active_pane(n, chat_left) and n.type == "TextControl" and n.name.strip()
            and not _inside_profile_button(n) and not _in_composer_box(n)
        ]
        user_ys = [n.rect[1] for n in pane_texts if n.name.strip().casefold() == "you"]
        last_user_y = max(user_ys) if user_ys else -10 ** 9
        left_edge = prompt.rect[0] - 40
        speakers = [
            n for n in pane_texts
            if n.rect[0] < left_edge and n.rect[1] > last_user_y
            and n.name.strip().casefold() != "you"
        ]
        if not speakers:
            return ""
        start_y = min(s.rect[1] for s in speakers)
        parts = [
            n.name.strip() for n in pane_texts
            if n.rect[1] >= start_y
            and n.rect[0] >= left_edge
            and n.name.strip().casefold() != "you"
        ]
    else:
        return ""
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
        self.headless_claim = None
        self._headless_proc = None
        self._headless_thread = None
        self._headless_lock = threading.Lock()
        self._headless_last_wait_log = 0.0
        self._headless_last_note = ""
        self.start_deadline = None
        self.guard = InputGuard(self.cfg.get("foreign_input_quiet_s", 10))
        self.ui = ClineUI(self)
        self._stop_event = threading.Event()
        # scheduling state for the watched window
        self.reset_at = None
        self.limit_seen_at = None
        self.limit_phrase = None
        self.limit_reset = None
        self.idle_since = None
        self.retry_count = 0
        self.network_retry_count = 0
        self.retry_wait_until = 0.0
        self.next_scan = 0.0
        self.goal_sends = 0
        self.chat_sends = 0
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
        self.manual_send_pending = False
        self.free_ram_mib = None
        self.low_ram = False
        self.ram_wait_logged = False
        self.wrong_workspace_logged = None
        self.handover_ctx_pct_seen = None
        self.busy_since = None
        self.busy_tail = ""
        self._last_hidden_warn_at = 0.0
        self._last_cleanup_at = 0.0
        self._last_slot_warn_at = 0.0
        self._last_sup_telemetry = ""
        self._stalled_tail_hash = ""
        self._stalled_tail_repeats = 0

    # --- API for the UI thread ---
    def update_ram(self, free_mib, low):
        self.free_ram_mib = free_mib
        self.low_ram = bool(low)

    def command(self, name, payload=None):
        if name == "ram_sample":
            free_mib, low = payload if isinstance(payload, tuple) and len(payload) == 2 else (None, False)
            self.update_ram(free_mib, low)
            return
        self.cmds.put((name, payload))

    def shutdown(self):
        self._stop_event.set()

    def emit(self, kind, data=None):
        self.out.put((kind, data))

    def log(self, message, level="info"):
        stamp = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}"
        self.emit("log", (f"[{stamp}] {message}", level))
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"[{stamp}] {message}\n")
        except OSError:
            pass

    def _enum_windows(self):
        mode = str(self.cfg.get("host_mode") or "auto").strip().casefold()
        include_browser = bool(self.cfg.get("watch_browser_chatgpt", True)) and mode != "cline"
        wins = enum_vscode_windows(include_browser_chatgpt=include_browser)
        return filter_windows_for_mode(wins, mode)

    def _host_kind(self, hwnd=None):
        mode = str(self.cfg.get("host_mode") or "auto").strip().casefold()
        target = hwnd if hwnd is not None else getattr(self, "hwnd", None)
        if target:
            try:
                pid = ctypes.wintypes.DWORD()
                user32.GetWindowThreadProcessId(target, ctypes.byref(pid))
                exe = process_exe_name(pid.value)
                if exe:
                    title = self._window_title(target)
                    return host_kind_for_exe(exe, title)
            except Exception:
                pass
        if mode in ("chatgpt", "cline"):
            return mode
        return "cline"

    def _is_unlimited(self):
        return is_unlimited_mode(self.cfg, self._host_kind())

    def _pick_window(self, wins):
        mode = str(self.cfg.get("host_mode") or "auto").strip().casefold()
        proj = str(self.cfg.get("project_name") or "").strip().casefold()
        scoped = filter_windows_for_mode(wins, "cline" if (proj and mode == "auto") else mode)
        free = [(hwnd, title) for hwnd, title in ((w[0], w[1]) for w in scoped) if not claimed(hwnd)]
        if not free:
            return None
        if proj and mode != "chatgpt":
            for hwnd, title in free:
                if proj in title.casefold():
                    return hwnd
            # Generic "Cline Desktop" title omits folder name; inspect workspace control inside UIA if >1 candidate.
            if len(free) > 1:
                import uiautomation as auto
                for hwnd, _ in free:
                    if self._host_kind(hwnd) == "chatgpt":
                        continue
                    try:
                        root = read_uia_tree(auto.ControlFromHandle(hwnd))
                        doc = self.ui.webview_root(root)
                        if doc is not None:
                            ws = parse_workspace_name(list(doc.walk()))
                            if ws and proj in ws.casefold():
                                return hwnd
                    except Exception:
                        continue
        return free[0][0]

    def _window_title(self, hwnd):
        if not hwnd:
            return ""
        try:
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return ""
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            return buf.value
        except Exception:
            return ""

    def _workspace_ok(self, state):
        if self._host_kind() == "chatgpt":
            return True
        proj = str(self.cfg.get("project_name") or "").strip().casefold()
        if not proj:
            return True
        ws = getattr(state, "workspace", None)
        if ws:
            return proj in ws.casefold()
        if proj in self._window_title(self.hwnd).casefold():
            return True
        # Cline Desktop ("Cline v0.0.52") hides the workspace path from the window title when
        # the status bar has not rendered a workspace badge; verify via launch command line.
        if self.hwnd:
            pid = ctypes.wintypes.DWORD()
            user32.GetWindowThreadProcessId(self.hwnd, ctypes.byref(pid))
            if process_exe_name(pid.value) == "cline-app.exe":
                # During UI reloads/hub restarts on another active workspace (e.g. Earlier),
                # never fall back to initial launch cmdline if another workspace is live.
                if self._headless_ready():
                    act = session_activity_for_workspace(
                        self._workspace_dir(),
                        sessions_dir=self.cfg.get("headless_sessions_dir", ""),
                        quiet_s=int(self.cfg.get("headless_quiet_after_desktop_s", 30) or 30),
                    )
                    if act["other_busy_count"] > 0:
                        return False
                cmd = _window_process_cmdline(self.hwnd)
                if cmd and proj in cmd.casefold():
                    return True
        return False

    def _ram_allows_action(self):
        if not self.cfg.get("pause_on_low_ram"):
            return True
        if self.free_ram_mib is None:
            return True
        min_mib = int(self.cfg.get("minimum_free_ram_mib", 1400))
        resume_mib = max(min_mib + 100, int(self.cfg.get("resume_free_ram_mib", min_mib + 100)))
        if self.ram_wait_logged:
            if self.free_ram_mib >= resume_mib:
                self.ram_wait_logged = False
                self.log("Free RAM recovered (%d MiB >= %d MiB); continuing automatically." % (self.free_ram_mib, resume_mib))
                return True
            return False
        if self.free_ram_mib < min_mib or self.low_ram:
            self.ram_wait_logged = True
            self.log("Free RAM low (%d MiB < %d MiB); waiting for memory before starting next idle turn." % (self.free_ram_mib, min_mib), "warn")
            return False
        return True

    def _get_window(self):
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return None
        import uiautomation as auto
        try:
            return auto.ControlFromHandle(self.hwnd)
        except Exception:
            return None

    def _focus_window(self, hwnd):
        if user32.GetForegroundWindow() == hwnd and not (getattr(user32, "IsIconic", None) and user32.IsIconic(hwnd)):
            return
        show_win = getattr(user32, "ShowWindow", None)
        if self.cfg.get("restore_minimized_when_idle"):
            if getattr(user32, "IsIconic", None) and user32.IsIconic(hwnd) and show_win:
                show_win(hwnd, 9)
            elif getattr(user32, "IsWindowVisible", None) and not user32.IsWindowVisible(hwnd) and show_win:
                show_win(hwnd, 4)
        user32.SetForegroundWindow(hwnd)
        if user32.GetForegroundWindow() != hwnd:
            set_pos = getattr(user32, "SetWindowPos", None)
            if set_pos:
                try:
                    # Raise covered ChatGPT/host windows when Chrome 9333 overlaps them.
                    set_pos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
                    set_pos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
                except Exception:
                    pass
            fg = user32.GetForegroundWindow()
            get_tid = getattr(user32, "GetWindowThreadProcessId", None)
            attach = getattr(user32, "AttachThreadInput", None)
            bring_top = getattr(user32, "BringWindowToTop", None)
            get_cur_tid = getattr(kernel32, "GetCurrentThreadId", None)
            if fg and get_tid and attach and get_cur_tid:
                try:
                    fg_tid = int(get_tid(fg, None) or 0)
                    our_tid = int(get_cur_tid() or 0)
                    if fg_tid and our_tid and fg_tid != our_tid:
                        attached = False
                        try:
                            attached = bool(attach(our_tid, fg_tid, True))
                            if bring_top:
                                bring_top(hwnd)
                            user32.SetForegroundWindow(hwnd)
                        finally:
                            if attached:
                                attach(our_tid, fg_tid, False)
                except Exception:
                    pass
            if user32.GetForegroundWindow() != hwnd and bring_top:
                try:
                    bring_top(hwnd)
                except Exception:
                    pass
        time.sleep(0.2)

    def _headless_cli(self):
        return find_cline_cli(self.cfg.get("headless_cli_path", ""))

    def _headless_ready(self):
        if self._host_kind() == "chatgpt":
            return False
        return bool(self.cfg.get("headless_attach") and self._workspace_dir() and self._headless_cli())

    def _release_slot(self):
        try:
            _SLOT_GATE.release(os.getpid(), self.hwnd or 0)
        except Exception:
            pass

    @staticmethod
    def _kill_proc_tree(proc):
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return
        except Exception:
            return
        pid = getattr(proc, "pid", None)
        if os.name == "nt" and pid:
            try:
                no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    timeout=5, capture_output=True, creationflags=no_win,
                )
            except Exception:
                pass
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _stop_headless_proc(self):
        with self._headless_lock:
            procs = [self._headless_proc, getattr(self, "_aux_headless_proc", None)]
        for proc in procs:
            self._kill_proc_tree(proc)

    def _stop_watching(self):
        self.state = self.IDLE
        self.start_deadline = None
        self.reset_at = self.limit_seen_at = self.idle_since = None
        self.limit_phrase = self.limit_reset = None
        self.retry_count = 0
        self.network_retry_count = 0
        self.chat_sends = 0
        self._stop_headless_proc()
        self._release_slot()
        try:
            _SLOT_GATE.release_all(os.getpid(), self.hwnd or 0)
        except Exception:
            pass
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
                    if self._headless_ready():
                        release_claim(self.claim)
                        self.claim = None
                    else:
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
                self.cfg.update(payload)
                self.guard.quiet_s = self.cfg.get("foreign_input_quiet_s", 10)
                self.next_scan = 0.0
            elif name == "send_now":
                self._send_now()
            elif name == "ram_sample":
                free_mib, low = payload if isinstance(payload, tuple) and len(payload) == 2 else (None, False)
                self.free_ram_mib = free_mib
                self.low_ram = bool(low)

    def _begin(self):
        if self.state != self.IDLE:
            return
        mode = str(self.cfg.get("host_mode") or "auto").strip().casefold()
        if self.hwnd and host_mode_mismatch(mode, self._host_kind(self.hwnd)):
            self.log(f"Refusing mismatched window hwnd={self.hwnd} ({self._host_kind(self.hwnd)}) for host_mode={mode}.", "warn")
            self.hwnd = None
        if not self.hwnd:
            wins = self._enum_windows()
            if wins:
                self.hwnd = self._pick_window(wins)
                self.emit("windows", [(h, t) for h, t, _ in wins])
        if self.hwnd and host_mode_mismatch(mode, self._host_kind(self.hwnd)):
            self.log(f"Refusing mismatched window hwnd={self.hwnd} ({self._host_kind(self.hwnd)}) for host_mode={mode}.", "warn")
            self.hwnd = None
        if not self.hwnd:
            if self._headless_ready():
                if not self.headless_claim:
                    self.headless_claim = claim_headless(self._workspace_dir())
                if not self.headless_claim:
                    self.log("Another watcher is already attached headlessly to this workspace.", "warn")
                    return
            else:
                msg = ("No ChatGPT / Dots window found; open ChatGPT/Dots first (Cline/VS Code excluded)."
                       if mode == "chatgpt" else "No Cline window found; open one with the Cline panel first.")
                self.log(msg, "warn")
                return
        elif not self.claim and not self._claim():
            self.log("Another copy of this tool is already watching that window.", "warn")
            return
        self.goal_sends = 0
        self.chat_sends = 0
        self.goal_sent = False
        self.handover_active = False
        self.handover_attempts = 0
        self.handover_count = 0
        self.retry_count = 0
        self.network_retry_count = 0
        self.retry_wait_until = 0
        self.pending_send = False
        self.pending_tail = ""
        self.pending_since = None
        self.goal_acknowledged = False
        self.focus_deferrals = 0
        self.focus_retry_at = 0.0
        self.manual_send_pending = False
        self.free_ram_mib = None
        self.low_ram = False
        self.ram_wait_logged = False
        self.wrong_workspace_logged = None
        self.handover_ctx_pct_seen = None
        self.busy_since = None
        self.busy_tail = ""
        self._last_sup_telemetry = ""
        self._stalled_tail_hash = ""
        self._stalled_tail_repeats = 0
        self._last_sup_guidance_at = 0.0
        self._last_sup_guidance_val = ("", False)
        self.next_scan = 0.0
        self.idle_since = self.reset_at = self.limit_seen_at = None
        self.limit_phrase = self.limit_reset = None
        self.run_deadline = time.monotonic() + 60 * self.cfg.get("max_run_minutes", 360)
        self.log("Run settings: %d min, idle %ds, scan %ds, max %d sends; dry run %s." % (
            self.cfg["max_run_minutes"], self.cfg["idle_quiet_s"], self.cfg["scan_interval_s"],
            self.cfg["goal_max_sends"], "ON" if self.cfg["dry_run"] else "OFF"))
        if self.cfg.get("keep_awake", True):
            keep_awake(True)
        delay = self.cfg.get("start_delay_s", 0)
        if delay <= 0:
            self.state = self.MONITORING
            if self.hwnd:
                label = "ChatGPT / Dots" if self._host_kind() == "chatgpt" else "Cline"
                self.log(f"Watching the selected {label} host (hwnd={self.hwnd}).")
            else:
                self.log(f"Attached headlessly to {self._workspace_dir()} via cline-cli.exe.")
        else:
            self.state = self.STARTING
            self.start_deadline = time.monotonic() + delay
            self.log(f"Autonomous control in {delay} s — let go of the mouse.")

    def _claim(self):
        if self.claim:
            release_claim(self.claim)
            self.claim = None
        claim = claim_window(self.hwnd)
        if not claim:
            return False
        self.claim = claim
        return True

    def release_claim(self):
        release_claim(self.claim)
        self.claim = None
        release_claim(self.headless_claim)
        self.headless_claim = None

    def run(self):
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():
            auto.SetGlobalSearchTimeout(3)
            while not self._stop_event.is_set():
                try:
                    self._process_commands()
                    self._tick()
                except Exception as exc:
                    self.log(f"Monitor error: {exc!r}", "bad")
                    time.sleep(2)
                time.sleep(0.5)
        self.release_claim()
        keep_awake(False)


    def _tick(self):
        if self.state == self.STARTING and time.monotonic() >= self.start_deadline:
            self.state = self.MONITORING
            if self.hwnd:
                label = "ChatGPT / Dots" if self._host_kind() == "chatgpt" else "Cline"
                self.log(f"Watching the selected {label} host (hwnd={self.hwnd}).")
            else:
                self.log(f"Attached headlessly to {self._workspace_dir()} via cline-cli.exe.")
        if self.state != self.MONITORING or (self.hwnd is None and self.headless_claim is None):
            return
        if self.run_deadline is not None and time.monotonic() >= self.run_deadline:
            if (self._is_unlimited() or self.cfg.get("_cli_autostart")) and self.cfg.get("auto_continue") and not self.cfg.get("dry_run") and self.cfg.get("auto_extend_autostart", True):
                self.run_deadline = time.monotonic() + 60 * self.cfg.get("max_run_minutes", 360)
                self.log("Extended watch window cleanly.")
            else:
                self.log("Watch deadline reached; stopping without interrupting active chat.", "warn")
                self._stop_watching()
                return
        now_mono = time.monotonic()
        if now_mono < self.next_scan:
            return
        next_scan = now_mono + self.cfg.get("scan_interval_s", 20)
        if self.focus_retry_at > now_mono:
            next_scan = min(next_scan, max(now_mono + 1.0, self.focus_retry_at + 0.25))
        quiet_s = int(self.cfg.get("idle_quiet_s", 180) or 0)
        if self.idle_since is not None and quiet_s > 0:
            rem_at = self.idle_since + quiet_s
            if rem_at > now_mono:
                next_scan = min(next_scan, max(now_mono + 1.0, rem_at + 0.25))
        self.next_scan = next_scan
        self._scan()

    def _workspace_dir(self):
        ws = str(self.cfg.get("workspace_dir") or "").strip()
        if ws and os.path.isdir(ws):
            return ws
        cp = str(self.cfg.get("handover_checkpoint_path") or "").strip()
        if cp:
            cand = os.path.dirname(os.path.dirname(cp))
            if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "package.json")):
                return cand
        return None

    def _run_supervisor_maintenance(self, force_cleanup=False):
        """Auto-cleanup tabs/RAM and restart CDP Chrome 9333 before waking Cline."""
        if self._host_kind() == "chatgpt":
            return
        if self.cfg.get("dry_run") or not self.cfg.get("intelligent_supervision", True):
            return
        ws = self._workspace_dir()
        if not ws:
            return
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        now = time.monotonic()
        min_cfg = int(self.cfg.get("minimum_free_ram_mib", 650) or 650)
        low_ram = self.free_ram_mib is not None and self.free_ram_mib < min_cfg
        periodic_hygiene = (now - getattr(self, "_last_cleanup_at", 0.0)) >= 480.0
        if (force_cleanup or low_ram or periodic_hygiene) and (now - getattr(self, "_last_cleanup_at", 0.0) >= 240.0):
            self._last_cleanup_at = now
            cleanup_script = os.path.join(ws, "scratch", "cu-cleanup.mjs")
            if os.path.isfile(cleanup_script):
                try:
                    subprocess.run(["node", cleanup_script, "--tabs", "--scratch", "--queue", "--semantic-titles", "--ram", "--max-tabs", "8"], cwd=ws, timeout=22, creationflags=no_win, capture_output=True)
                    sampled = _sample_free_ram_mib()
                    if sampled is not None:
                        self.free_ram_mib = sampled
                        self.low_ram = sampled < min_cfg
                    self.log(f"Supervisor cleanup freed RAM -> {self.free_ram_mib} MiB free.")
                except Exception:
                    pass
        if not force_cleanup and (now - getattr(self, "_last_unpark_harvest_at", 0.0)) >= 900.0:
            self._last_unpark_harvest_at = now
            batch_script = os.path.join(ws, "scratch", "cu-run-batch.mjs")
            if os.path.isfile(batch_script):
                try:
                    subprocess.run(["node", batch_script, "--unpark-fixable", "--unpark-sr", "--unpark-otp"], cwd=ws, timeout=20, creationflags=no_win, capture_output=True)
                    p = subprocess.run(["node", batch_script, "--list", "--limit", "15", "--include-remote"], cwd=ws, timeout=10, creationflags=no_win, capture_output=True, text=True, encoding="utf-8", errors="replace")
                    m_cnt = re.search(r"ELIGIBLE FAST-ATS \((\d+)\)", p.stdout or "")
                    if m_cnt and int(m_cnt.group(1)) < 12 and (now - getattr(self, "_last_harvest_at", 0.0)) >= 1500.0:
                        self._last_harvest_at = now
                        tsx_cli = os.path.join(ws, "node_modules", "tsx", "dist", "cli.mjs")
                        vc_script = os.path.join(ws, "scripts", "harvest-vc-portfolios.ts")
                        if os.path.isfile(tsx_cli) and os.path.isfile(vc_script):
                            try:
                                subprocess.run(["node", tsx_cli, vc_script, "--add-boards", "--apply-db"], cwd=ws, timeout=130, creationflags=no_win, capture_output=True)
                                self.log("Supervisor ran harvest-vc-portfolios (--add-boards --apply-db).")
                            except Exception:
                                pass
                        best_script = os.path.join(ws, "scripts", "harvest-best-jobs.ts")
                        if os.path.isfile(tsx_cli) and os.path.isfile(best_script):
                            try:
                                subprocess.run(["node", tsx_cli, best_script, "--with-hiringcafe-cdp", "--apply-db"], cwd=ws, timeout=130, creationflags=no_win, capture_output=True)
                                self.log("Supervisor ran harvest-best-jobs (--with-hiringcafe-cdp --apply-db).")
                            except Exception:
                                pass
                        harvest_script = os.path.join(ws, "scripts", "harvest-100-hourly-jobs.ts")
                        if os.path.isfile(tsx_cli) and os.path.isfile(harvest_script):
                            h_env = dict(os.environ)
                            h_env["HARVEST_MAX_BOARDS"] = "500"
                            h_env["HARVEST_MAX_WAVES"] = "1"
                            h_env["HARVEST_SKIP_WORKDAY"] = "1"
                            h_env["HARVEST_SKIP_BEST_EXT"] = "1"
                            h_env["HARVEST_SKIP_JOBSPY"] = "1"
                            subprocess.run(["node", tsx_cli, harvest_script], cwd=ws, env=h_env, timeout=120, creationflags=no_win, capture_output=True)
                            self.log("Supervisor replenished fast-ATS queue from companies.json (pool was < 12).")
                except Exception:
                    pass
        if not force_cleanup and (now - getattr(self, "_last_outreach_at", 0.0)) >= 7200.0:
            self._last_outreach_at = now
            tsx_cli = os.path.join(ws, "node_modules", "tsx", "dist", "cli.mjs")
            outreach_script = os.path.join(ws, "scripts", "send-outreach-batch.ts")
            if os.path.isfile(tsx_cli) and os.path.isfile(outreach_script):
                try:
                    p_out = subprocess.run(["node", tsx_cli, outreach_script, "--send", "--limit", "3"], cwd=ws, timeout=60, creationflags=no_win, capture_output=True, text=True, encoding="utf-8", errors="replace")
                    if p_out.returncode == 0 and re.search(r"\[SENT\]", p_out.stdout or "", re.I):
                        self.log("Supervisor sent bounded Quant/Tier-1 outreach follow-up batch (cap<=12/day).")
                except Exception:
                    pass
        try:
            with socket.create_connection(("127.0.0.1", 9333), timeout=0.6):
                chrome_up = True
        except OSError:
            chrome_up = False
        chrome_floor = max(min_cfg + 100, 720)
        if not chrome_up and (self.free_ram_mib is None or self.free_ram_mib >= chrome_floor):
            launch_script = os.path.join(ws, "scratch", "cu-launch2.mjs")
            if os.path.isfile(launch_script):
                try:
                    detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                    subprocess.Popen(["node", launch_script], cwd=ws, creationflags=detached | no_win, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self.log("Supervisor launched Chrome 9333 because CDP was down.")
                except Exception:
                    pass

    def _collect_supervisor_guidance(self, tail=""):
        """Collect concise goal/pool telemetry and detect repeat idle stalls for Cline guidance."""
        if self._host_kind() == "chatgpt":
            return "", False
        ws = self._workspace_dir()
        if not ws or not self.cfg.get("intelligent_supervision", True):
            return "", False
        now_m = time.monotonic()
        if not tail and (now_m - getattr(self, "_last_sup_guidance_at", 0.0)) < 45.0:
            cached_notes, goal_done_ext = getattr(self, "_last_sup_guidance_val", ([], False))
            if isinstance(cached_notes, str):
                return cached_notes, goal_done_ext
            notes = list(cached_notes) if isinstance(cached_notes, list) else []
            return ("[SUPERVISOR] " + " | ".join(notes)) if notes else "", goal_done_ext
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        notes = []
        goal_done_ext = False
        if (now_m - getattr(self, "_last_sup_guidance_at", 0.0)) >= 45.0:
            goal_script = os.path.join(ws, "scripts", "goal-status.mjs")
            if os.path.isfile(goal_script):
                try:
                    p = subprocess.run(["node", goal_script], cwd=ws, timeout=5, creationflags=no_win, capture_output=True, text=True, encoding="utf-8", errors="replace")
                    line = (p.stdout or "").strip().splitlines()[-1] if p.stdout else ""
                    if line:
                        notes.append(line)
                        m_app = re.search(r"\bapplied=(\d+)\b", line)
                        m_tgt = re.search(r"\btarget=(\d+)\b", line)
                        if m_app and m_tgt and int(m_app.group(1)) >= int(m_tgt.group(1)):
                            goal_done_ext = True
                except Exception:
                    pass
            batch_script = os.path.join(ws, "scratch", "cu-run-batch.mjs")
            if os.path.isfile(batch_script):
                try:
                    p_all = subprocess.run(["node", batch_script, "--list", "--limit", "5", "--include-remote"], cwd=ws, timeout=7, creationflags=no_win, capture_output=True, text=True, encoding="utf-8", errors="replace")
                    out_all = p_all.stdout or ""
                    m_all = re.search(r"ELIGIBLE FAST-ATS \((\d+)\)", out_all)
                    lane_ats = str(self.cfg.get("lane1_ats") or "ashby,greenhouse,teamtailor,recruitee").strip()
                    p_lane = subprocess.run(["node", batch_script, "--list", "--limit", "5", "--include-remote", "--ats", lane_ats], cwd=ws, timeout=7, creationflags=no_win, capture_output=True, text=True, encoding="utf-8", errors="replace")
                    m_lane = re.search(r"ELIGIBLE FAST-ATS \((\d+)\)", p_lane.stdout or "")
                    all_cnt = int(m_all.group(1)) if m_all else None
                    lane_cnt = int(m_lane.group(1)) if m_lane else all_cnt
                    if lane_cnt is not None:
                        notes.append(f"fast_eligible={lane_cnt} (all_fast={all_cnt if all_cnt is not None else lane_cnt})")
                        if lane_cnt == 0 and all_cnt and all_cnt > 0:
                            notes.append("lane_ats=0 but all_fast>0 -> run without --ats restriction (smartrecruiters/lever/breezy available)")
                        elif (all_cnt if all_cnt is not None else lane_cnt) == 0:
                            notes.append("pool=0 -> run harvest with HARVEST_MAX_BOARDS=300 first!")
                except Exception:
                    pass
            self._last_sup_guidance_at = now_m
            self._last_sup_guidance_val = (list(notes), goal_done_ext)
        else:
            cached_notes, goal_done_ext = getattr(self, "_last_sup_guidance_val", ([], False))
            notes = list(cached_notes) if isinstance(cached_notes, list) else []
        if tail:
            row_ids = re.findall(r"(?:best|harvest|autoaply|hunt)_[0-9]+_[a-z0-9]+", tail)
            sig = "|".join(sorted(set(row_ids[:3])))
            if sig and sig == getattr(self, "_stalled_tail_hash", ""):
                self._stalled_tail_repeats = getattr(self, "_stalled_tail_repeats", 0) + 1
                if self._stalled_tail_repeats >= 1:
                    notes.append(f"ANTI-STALL: same row(s) repeated ({sig}); IMMEDIATELY run `node scratch/cu-run-batch.mjs --park {','.join(row_ids[:2])} LLM_STUCK` and move to next!")
            else:
                self._stalled_tail_hash = sig
                self._stalled_tail_repeats = 0
        if not notes:
            return "", goal_done_ext
        return "[SUPERVISOR] " + " | ".join(notes), goal_done_ext

    def _log_headless_throttled(self, key, msg, level="info", interval_s=120.0):
        now = time.monotonic()
        if self._headless_last_note != key or (now - self._headless_last_wait_log) >= interval_s:
            self._headless_last_note = key
            self._headless_last_wait_log = now
            self.log(msg, level)

    def _active_cli_pids(self):
        pids = set()
        for attr in ("_headless_proc", "_aux_headless_proc"):
            proc = getattr(self, attr, None)
            try:
                if proc is not None and proc.poll() is None and proc.pid:
                    pids.add(int(proc.pid))
            except Exception:
                pass
        return pids

    def _run_headless_process(self, cli_exe, ws, prompt, reason, lane=0):
        provider = str(self.cfg.get("headless_provider") or "free-inference").strip()
        model = str(self.cfg.get("headless_model") or "glm-5.3-flash").strip()
        timeout_s = max(60, int(self.cfg.get("headless_turn_timeout_s", 600) or 600))
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        env = dict(os.environ)
        env["CLINE_TRUST_WORKSPACE"] = "1"
        cmd = [cli_exe, "--json", "-c", ws, "-P", provider, "-m", model, "-y", "-t", str(timeout_s), prompt]
        last_assistant = ""
        done_text = ""
        last_tokens = None
        errors = []
        proc = None
        rc = -1
        lane_attr = "_headless_proc" if int(lane or 0) == 0 else "_aux_headless_proc"
        lane_label = "" if int(lane or 0) == 0 else f" [lane {int(lane) + 1}]"
        wall_timed_out = [False]
        wall_timer = None
        try:
            proc = subprocess.Popen(
                cmd, cwd=ws, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", env=env, creationflags=no_win,
            )
            with self._headless_lock:
                setattr(self, lane_attr, proc)
            def _on_wall_timeout():
                wall_timed_out[0] = True
                self._kill_proc_tree(proc)
            wall_timer = threading.Timer(timeout_s + 45, _on_wall_timeout)
            wall_timer.daemon = True
            wall_timer.start()
            stderr_lines = []
            def _drain_stderr():
                try:
                    for ln in proc.stderr:
                        s = ln.strip()
                        if s:
                            stderr_lines.append(s)
                except Exception:
                    pass
            err_t = threading.Thread(target=_drain_stderr, daemon=True)
            err_t.start()
            if proc.stdout is not None:
                for line in proc.stdout:
                    if self._stop_event.is_set() or (self.run_deadline is not None and time.monotonic() >= self.run_deadline):
                        self._kill_proc_tree(proc)
                        break
                    ev = parse_cli_json_line(line)
                    if ev is None:
                        continue
                    if ev.get("text"):
                        if ev.get("type") == "agent_event" and ev.get("event_type") == "content_end":
                            last_assistant = ev["text"]
                        else:
                            done_text = ev["text"]
                    if ev.get("error"):
                        errors.append(ev["error"])
                    if ev.get("input_tokens") is not None:
                        last_tokens = ev["input_tokens"]
            rc = proc.wait()
            err_t.join(timeout=2)
            for s in stderr_lines:
                ev = parse_cli_json_line(s)
                errors.append(ev["error"] if (ev and ev.get("error")) else s)
        except Exception as exc:
            errors.append(repr(exc))
        finally:
            if wall_timer is not None:
                try:
                    wall_timer.cancel()
                except Exception:
                    pass
            self._kill_proc_tree(proc)
            with self._headless_lock:
                if getattr(self, lane_attr, None) is proc:
                    setattr(self, lane_attr, None)
            if int(lane or 0) == 0:
                self._release_slot()
            else:
                try:
                    _SLOT_GATE.release(os.getpid(), self.hwnd or 0, lane=lane)
                except Exception:
                    pass
        if wall_timed_out[0] and not any("timed out" in str(e).lower() for e in errors):
            errors.append(f"run timed out after {timeout_s}s")
        tail_snip = (done_text or last_assistant or "").strip()
        if not tail_snip and errors:
            tail_snip = " ".join(str(e) for e in errors[-2:])
        if tail_snip:
            self._last_headless_tail = tail_snip[-4000:]
        if self._stop_event.is_set():
            return
        goal_marker = str(self.cfg.get("goal_done_marker") or "GOAL REACHED")
        if self.cfg.get("goal") and (exact_marker(last_assistant, goal_marker) or exact_marker(done_text, goal_marker)):
            ws_chk = self._workspace_dir()
            goal_script = os.path.join(ws_chk, "scripts", "goal-status.mjs") if ws_chk else ""
            verified_done = not (goal_script and os.path.isfile(goal_script))
            if not verified_done:
                try:
                    _, verified_done = self._collect_supervisor_guidance("")
                except Exception:
                    verified_done = False
            if verified_done:
                self.goal_acknowledged = True
                self.log(f"Headless turn{lane_label} verified goal completion marker; stopping watcher cleanly.")
                self._stop_watching()
                return
            self.log(f"Ignored premature {goal_marker!r} marker{lane_label} because goal-status.mjs target is not reached.", "warn")
        err_blob = "\n".join(errors)
        if err_blob and any(AUTH_ERROR.search(e) for e in errors):
            self.log(f"Headless authentication error{lane_label} ({errors[0][:120]}); fix provider auth manually.", "warn")
            self._stop_watching()
            return
        phrase, reset = detect_limit_notice(errors) if errors else (None, None)
        if phrase:
            self.limit_phrase, self.limit_reset = phrase, reset
            self.limit_seen_at = dt.datetime.now()
            if int(lane or 0) == 0:
                self.idle_since = time.monotonic()
            self.log(f"Headless hit limit notice{lane_label} ({phrase[:80]}); scheduling automatic resume.", "warn")
            self.emit("status", dict(action="wait_limit", busy=False, limit=phrase[:60], reset=str(reset) if reset else None))
            return
        if rc != 0 and errors and re.search(r"too many concurrent requests|concurrent.*limit", err_blob, re.I):
            self.concurrent_retry_count = getattr(self, "concurrent_retry_count", 0) + 1
            wait = min(45 * min(self.concurrent_retry_count, 4), 180)
            now_m = time.monotonic()
            # Cool down multi-lane expansion for 2 minutes whenever the 2-slot API limit triggers.
            self.concurrent_cooldown_until = max(getattr(self, "concurrent_cooldown_until", 0.0), now_m + 120.0)
            if int(lane or 0) == 0:
                self.retry_wait_until = now_m + wait
                self.idle_since = now_m
            else:
                self._aux_retry_wait_until = now_m + wait
            self.log(f"FreeInference 2-slot concurrency busy{lane_label} ({errors[0][:100]}); dividing/backing off {wait}s.", "warn")
            self.emit("status", dict(action="slot_wait", busy=False, limit="2-slot API busy — backing off", reset=None))
            return
        if rc != 0 and errors and re.search(r"\brun timed out after \d+s\b", err_blob, re.I):
            self.concurrent_retry_count = 0
            if int(lane or 0) == 0:
                self.retry_count = 0
                self.network_retry_count = 0
                self.retry_wait_until = time.monotonic() + 15
                self.idle_since = time.monotonic()
            else:
                self._aux_retry_wait_until = time.monotonic() + 15
            self.log(f"Headless turn{lane_label} hit time budget ({errors[0][:100]}); starting fresh batch after 15s.", "warn")
            self.emit("status", dict(action="headless_wait", busy=False, limit="Headless turn budget reached — continuing", reset=None))
            return
        if rc != 0 and errors and NETWORK_ERROR.search(err_blob):
            self.network_retry_count += 1
            base_wait = int(self.cfg.get("network_retry_wait_s", 30))
            wait = min(base_wait * min(self.network_retry_count, 8), int(self.cfg.get("retry_wait_s", 600)))
            if int(lane or 0) == 0:
                self.retry_wait_until = time.monotonic() + wait
            else:
                self._aux_retry_wait_until = time.monotonic() + wait
            self.log(f"Headless network error{lane_label} ({errors[0][:100]}); retrying in {wait}s.", "warn")
            self.emit("status", dict(action="network_wait", busy=False, limit="Headless network wait", reset=None))
            return
        if rc != 0:
            self.retry_count += 1
            max_r = int(self.cfg.get("max_retries", 6))
            err_msg = (errors[0][:120] if errors else f"exit={rc}")
            if self.retry_count >= max_r:
                cooldown = max(120, int(self.cfg.get("retry_wait_s", 600)))
                target_wait = time.monotonic() + cooldown
                self.retry_count = max(0, max_r - 2)
                self.log(f"Headless retry cap reached{lane_label} ({err_msg}); cooling down {cooldown}s.", "warn")
            else:
                wait = min(int(self.cfg.get("api_retry_wait_s", 30)) * self.retry_count, int(self.cfg.get("retry_wait_s", 600)))
                target_wait = time.monotonic() + wait
                self.log(f"Headless turn failed{lane_label} ({err_msg}); retrying in {wait}s ({self.retry_count}/{max_r}).", "warn")
            if int(lane or 0) == 0:
                self.retry_wait_until = target_wait
                self.idle_since = time.monotonic()
            else:
                self._aux_retry_wait_until = target_wait
            return
        self.retry_count = 0
        self.network_retry_count = 0
        self.concurrent_retry_count = 0
        self.goal_acknowledged = True
        if int(lane or 0) == 0:
            self.idle_since = time.monotonic()
        self.log(f"Headless turn #{self.goal_sends}{lane_label} finished (rc=0, tokens={last_tokens}, trigger={reason}).")
        self.emit("status", dict(action="headless_wait", busy=False, limit="Headless turn complete — cooling down", reset=None))

    def _can_divide_two_lanes(self, activity):
        if not self.cfg.get("divide_two_lanes", True):
            return False
        if int(self.cfg.get("max_concurrent_requests", 2) or 2) < 2:
            return False
        if not self.cfg.get("auto_continue") or self.cfg.get("dry_run"):
            return False
        if self.limit_phrase:
            return False
        if time.monotonic() < getattr(self, "concurrent_cooldown_until", 0.0):
            return False
        if activity.get("other_busy_count", 0) > 0 or activity.get("target_external_busy") or activity.get("target_desktop_busy"):
            return False
        min_ram = int(self.cfg.get("second_lane_min_ram_mib", 900) or 900)
        if self.free_ram_mib is not None and self.free_ram_mib < min_ram:
            return False
        return True

    def _maybe_start_second_headless_lane(self, reason="detached"):
        aux_t = getattr(self, "_aux_headless_thread", None)
        if aux_t is not None and aux_t.is_alive():
            return False
        ws = self._workspace_dir()
        cli_exe = self._headless_cli()
        if not ws or not cli_exe or not self.headless_claim:
            return False
        now_m = time.monotonic()
        if now_m < getattr(self, "_aux_retry_wait_until", 0.0):
            return False
        if self.cfg.get("network_probe_on_send") and not self.cfg.get("dry_run") and not is_network_reachable():
            return False
        activity = session_activity_for_workspace(
            ws,
            sessions_dir=self.cfg.get("headless_sessions_dir", ""),
            quiet_s=int(self.cfg.get("headless_quiet_after_desktop_s", 60) or 60),
            own_pids=self._active_cli_pids(),
        )
        if not self._can_divide_two_lanes(activity) or not self._ram_allows_action():
            return False
        max_slots = int(self.cfg.get("max_concurrent_requests", 2))
        ok_slot, _ = _SLOT_GATE.acquire(os.getpid(), self.hwnd or 0, max_slots=max_slots, reserve_external=0, lane=1)
        if not ok_slot:
            return False
        lane2_ats = str(self.cfg.get("lane2_ats") or "smartrecruiters,lever,breezy").strip()
        sup_note, goal_done_ext = self._collect_supervisor_guidance(getattr(self, "_last_headless_tail", ""))
        if goal_done_ext:
            _SLOT_GATE.release(os.getpid(), self.hwnd or 0, lane=1)
            return False
        checkpoint = read_checkpoint(self.cfg.get("handover_checkpoint_path", ""))
        prompt = build_headless_prompt(
            self.cfg,
            sup_note=sup_note,
            checkpoint_text=checkpoint,
            lane_info={"lane": 1, "total_lanes": 2, "ats": lane2_ats, "claim_owner": "headless-lane-2"},
        )
        self.goal_sends += 1
        t = threading.Thread(
            target=self._run_headless_process,
            args=(cli_exe, ws, prompt, reason, 1),
            daemon=True,
        )
        self._aux_headless_thread = t
        self.log(f"2-divide Lane 2/2 attached to {ws} (--ats {lane2_ats}; Earlier idle & {self.free_ram_mib} MiB free).")
        t.start()
        return True

    def _tick_headless(self, reason="detached"):
        """Attach to configured workspace headlessly via documented `cline-cli.exe` when UI host is busy on another project or hidden."""
        if self._headless_thread is not None and self._headless_thread.is_alive():
            self._maybe_start_second_headless_lane(reason)
            aux_alive = getattr(self, "_aux_headless_thread", None) is not None and self._aux_headless_thread.is_alive()
            status_txt = f"Headless active x2 ({reason})" if aux_alive else f"Headless active ({reason})"
            self.emit("status", dict(action="headless_running", busy=True, limit=status_txt, reset=None))
            return
        ws = self._workspace_dir()
        cli_exe = self._headless_cli()
        if not ws or not cli_exe:
            return
        if not self.headless_claim:
            self.headless_claim = claim_headless(ws)
        if not self.headless_claim:
            self._log_headless_throttled("claim_busy", "Another watcher already owns headless attach for this workspace.")
            self.emit("status", dict(action="headless_wait", busy=False, limit="Headless owned by sibling watcher", reset=None))
            return
        decision = goal_decision(self.cfg.get("goal", ""), False, self.goal_sends, self.cfg.get("goal_max_sends", 30))
        if decision == "stop_cap":
            self.log("Goal send cap (%d) reached in headless mode; stopping." % self.cfg.get("goal_max_sends", 30), "warn")
            self._stop_watching()
            return
        if self.limit_phrase:
            now_dt = dt.datetime.now()
            if self.limit_seen_at is None:
                self.limit_seen_at = now_dt
            if self.reset_at is None:
                if self.cfg.get("freeinference_daily_reset") and re.search(r"daily cost quota exceeded|daily quota exceeded|daily_quota_exceeded", self.limit_phrase or "", re.I):
                    utc = dt.datetime.now(dt.timezone.utc)
                    self.reset_at = (utc + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).astimezone().replace(tzinfo=None)
                else:
                    self.reset_at = self.limit_reset
            if self.reset_at is None:
                if now_dt - self.limit_seen_at >= dt.timedelta(minutes=self.cfg.get("max_unknown_limit_minutes", 30)):
                    self.reset_at = now_dt
                else:
                    self.emit("status", dict(action="wait_limit", busy=False, limit=self.limit_phrase[:60], reset=None))
                    return
            if now_dt < self.reset_at + dt.timedelta(seconds=self.cfg.get("send_delay_after_reset_s", 60)):
                self.emit("status", dict(action="wait_limit", busy=False, limit=self.limit_phrase[:60], reset=str(self.reset_at)))
                return
            self.limit_phrase = self.limit_reset = self.reset_at = self.limit_seen_at = None
        now_m = time.monotonic()
        if now_m < self.retry_wait_until:
            self.emit("status", dict(action="headless_wait", busy=False, limit="Cooling down before headless retry", reset=None))
            return
        activity = session_activity_for_workspace(
            ws, sessions_dir=self.cfg.get("headless_sessions_dir", ""),
            quiet_s=int(self.cfg.get("headless_quiet_after_desktop_s", 60) or 60),
            own_pids=self._active_cli_pids(),
        )
        if activity["target_busy"]:
            self.idle_since = None
            sid = activity["target_session_id"] or "desktop"
            self._log_headless_throttled(f"desk:{sid}", f"UI shows {reason}, but {sid} is still running Jobscraper-next in background hub; holding headless launch.")
            self.emit("status", dict(action="desktop_active", busy=True, limit=f"Background session {sid} active", reset=None))
            return
        if self.idle_since is None:
            self.idle_since = now_m
        quiet_s = int(self.cfg.get("idle_quiet_s", 20) or 20)
        if now_m - self.idle_since < quiet_s:
            self.emit("status", dict(action="headless_wait", busy=False, limit=f"Headless attach queued ({reason})", reset=None))
            return
        if self.cfg.get("network_probe_on_send") and not self.cfg.get("dry_run") and not is_network_reachable():
            self.retry_wait_until = now_m + 20
            self._log_headless_throttled("net_off", "Network offline; deferring headless attach until connectivity returns.")
            self.emit("status", dict(action="network_wait", busy=False, limit="Network offline — waiting", reset=None))
            return
        if not self._ram_allows_action():
            self._run_supervisor_maintenance(force_cleanup=True)
            if not self._ram_allows_action():
                self.emit("status", dict(action="ram_wait", busy=False, limit=f"Free RAM {self.free_ram_mib} MiB — waiting", reset=None))
                return
        self._run_supervisor_maintenance(force_cleanup=False)
        sup_note, goal_done_ext = self._collect_supervisor_guidance(getattr(self, "_last_headless_tail", ""))
        if goal_done_ext:
            self.log("Supervisor verified goal already reached; stopping watcher cleanly.")
            self._stop_watching()
            return
        if not self.cfg.get("auto_continue"):
            self.emit("status", dict(action="observe", busy=False, limit=f"Headless armed ({reason}); auto_continue OFF", reset=None))
            return
        max_slots = int(self.cfg.get("max_concurrent_requests", 2))
        reserve = activity["other_busy_count"] + (1 if activity["target_external_busy"] else 0)
        ok_slot, active_cnt = _SLOT_GATE.acquire(
            os.getpid(), self.hwnd or 0, max_slots=max_slots, reserve_external=reserve
        )
        if not ok_slot:
            self._log_headless_throttled(
                "slots", f"{active_cnt}/{max_slots} concurrent LLM slots active (other={activity['other_busy_count']}); staggering headless turn.", interval_s=60.0
            )
            self.emit("status", dict(action="slot_wait", busy=False, limit=f"{active_cnt}/{max_slots} LLM slots busy", reset=None))
            return
        checkpoint = read_checkpoint(self.cfg.get("handover_checkpoint_path", ""))
        two_lane_ok = self._can_divide_two_lanes(activity)
        lane_pool_empty = "fast_eligible=0" in (sup_note or "")
        lane1_ats = str(self.cfg.get("lane1_ats") or "ashby,greenhouse,teamtailor,recruitee").strip() if (two_lane_ok and not lane_pool_empty) else ""
        lane_info = {"lane": 0, "total_lanes": 2 if two_lane_ok else 1, "ats": lane1_ats, "claim_owner": "headless-lane-1"}
        prompt = build_headless_prompt(self.cfg, sup_note=sup_note, checkpoint_text=checkpoint, lane_info=lane_info)
        if self.cfg.get("dry_run"):
            self._release_slot()
            self.idle_since = time.monotonic()
            self._log_headless_throttled("dry_run", f"DRY-RUN: would launch headless cline-cli turn in {ws} ({len(prompt)} chars).", interval_s=30.0)
            return
        sends_cap = int(self.cfg.get("handover_after_sends", 0) or 0)
        if sends_cap > 0 and self.chat_sends >= sends_cap:
            self.log(f"Headless prompt cap ({self.chat_sends}/{sends_cap}) reached; rotating fresh headless context.")
            self.chat_sends = 0
            self._last_headless_tail = ""
            self._stalled_tail_hash = ""
            self._stalled_tail_repeats = 0
        self.goal_sends += 1
        self.chat_sends += 1
        self.goal_sent = True
        self.idle_since = None
        self.goal_acknowledged = False
        self._headless_last_note = ""
        self.log(f"Headless turn #{self.goal_sends} attached to {ws} via cline-cli.exe ({reason}).")
        self.emit("status", dict(action="headless_running", busy=True, limit=f"Headless turn #{self.goal_sends} running", reset=None))
        t = threading.Thread(target=self._run_headless_process, args=(cli_exe, ws, prompt, reason), daemon=True)
        self._headless_thread = t
        t.start()

    def _scan(self):
        """One read-decide-act pass over the watched window (with seamless headless fallback)."""
        if self._headless_thread is not None and self._headless_thread.is_alive():
            self.emit("status", dict(action="headless_running", busy=True, limit="Headless turn running", reset=None))
            return
        mode = str(self.cfg.get("host_mode") or "auto").strip().casefold()
        if self.hwnd and host_mode_mismatch(mode, self._host_kind(self.hwnd)):
            self.log(f"Refusing mismatched host window (hwnd={self.hwnd}, actual={self._host_kind(self.hwnd)}, mode={mode}); stopping.", "warn")
            self._stop_watching()
            return
        if self.hwnd is None:
            if self._headless_ready():
                self._tick_headless("no_host_window")
                return
            if not self.claim:
                return
        if self.hwnd and is_window_cloaked(self.hwnd):
            if self._headless_ready():
                self._release_slot()
                self._tick_headless("host_cloaked")
                return
            now = time.monotonic()
            if now - getattr(self, "_last_hidden_warn_at", 0.0) >= 120.0:
                self._last_hidden_warn_at = now
                self.log(f"Host window (hwnd={self.hwnd}) is on an inactive Virtual Desktop — switch desktop (Win+Ctrl+Right/Left) so UIA can read.", "warn")
            self.emit("status", dict(action="host_cloaked", busy=None, limit="On inactive Virtual Desktop — switch desktop", reset=None))
            return
        host_kind_early = self._host_kind()
        host_label = "ChatGPT / Dots host" if host_kind_early == "chatgpt" else "Cline host"
        short_host = "ChatGPT / Dots" if host_kind_early == "chatgpt" else "Cline"
        if self.hwnd and user32.IsIconic(self.hwnd):
            if self._headless_ready():
                self._release_slot()
                self._tick_headless("host_minimized")
                return
            if self.cfg.get("restore_minimized_when_idle") and not self.guard.user_busy():
                import uiautomation as auto
                user32.ShowWindow(self.hwnd, 9)  # SW_RESTORE
                time.sleep(0.9)
                try:
                    wake_accessibility(auto.ControlFromHandle(self.hwnd))
                except Exception:
                    pass
                self.log(f"Restored minimized {host_label} while idle so UIA can inspect.")
                if user32.IsIconic(self.hwnd):
                    return
            else:
                now = time.monotonic()
                if now - getattr(self, "_last_hidden_warn_at", 0.0) >= 120.0:
                    self._last_hidden_warn_at = now
                    self.log(f"Host window (hwnd={self.hwnd}) is minimized — unminimize once so UIA can read & hand over.", "warn")
                self.emit("status", dict(action="host_minimized", busy=None, limit="Host window minimized — unminimize once", reset=None))
                return
        if self.hwnd and not user32.IsWindow(self.hwnd):
            release_claim(self.claim)
            self.claim = None
            self.hwnd = None
            self.wrong_workspace_logged = None
            if self._headless_ready():
                self._tick_headless("no_host_window")
            else:
                self.log(f"{short_host} host window closed; triggering recovery.", "warn")
                self.emit("status", dict(action="host_lost", busy=False, limit="Host window closed", reset=None))
                self._stop_watching()
            return
        if self.hwnd and not user32.IsWindowVisible(self.hwnd):
            if self._headless_ready():
                self._release_slot()
                self._tick_headless("host_hidden")
                return
            if self.cfg.get("restore_minimized_when_idle") and not self.guard.user_busy():
                import uiautomation as auto
                user32.ShowWindow(self.hwnd, 4)  # SW_SHOWNOACTIVATE reveals tray-hidden Tauri window
                time.sleep(0.9)
                try:
                    wake_accessibility(auto.ControlFromHandle(self.hwnd))
                except Exception:
                    pass
                self.log(f"Revealed tray-hidden {host_label} while idle so UIA can inspect.")
                if not user32.IsWindowVisible(self.hwnd):
                    return
            else:
                now = time.monotonic()
                if now - getattr(self, "_last_hidden_warn_at", 0.0) >= 120.0:
                    self._last_hidden_warn_at = now
                    self.log(f"Host window (hwnd={self.hwnd}) is hidden in tray — open once so UIA can read.", "warn")
                self.emit("status", dict(action="host_hidden", busy=None, limit="Host window hidden in tray", reset=None))
                return
        try:
            root = self.ui.snapshot()
        except RuntimeError as exc:
            msg_exc = str(exc)
            if any(p in msg_exc for p in ("covered or minimized", "Accessibility scan incomplete", "Accessibility tree changed")):
                if self._headless_ready():
                    self._release_slot()
                    reason = (
                        "uia_incomplete" if "incomplete" in msg_exc
                        else ("uia_changed" if "tree changed" in msg_exc else "host_covered")
                    )
                    self._tick_headless(reason)
                    return
                now_cov = time.monotonic()
                root = None
                if (host_kind_early == "chatgpt" and self.cfg.get("restore_minimized_when_idle")
                        and not self.guard.user_busy()
                        and now_cov - getattr(self, "_last_cover_recover_at", 0.0) >= 20.0):
                    self._last_cover_recover_at = now_cov
                    try:
                        import uiautomation as auto
                        self._focus_window(self.hwnd)
                        wake_accessibility(auto.ControlFromHandle(self.hwnd))
                        root = self.ui.snapshot()
                    except Exception:
                        root = None
                if root is None:
                    now = time.monotonic()
                    if now - getattr(self, "_last_hidden_warn_at", 0.0) >= 120.0:
                        self._last_hidden_warn_at = now
                        self.log(f"Host window (hwnd={self.hwnd}) UIA unavailable ({msg_exc}) — keep {short_host} visible so UIA can read & hand over.", "warn")
                    self.emit("status", dict(action="host_hidden", busy=None, limit="Host covered/UIA incomplete — keep visible", reset=None))
                    return
            else:
                raise
        host_kind = self._host_kind()
        unlimited = self._is_unlimited()
        doc = self.ui.webview_root(root)
        if doc is None:
            if self._headless_ready():
                self._release_slot()
                self._tick_headless("no_webview")
            return
        state = read_state(doc, self.cfg.get("goal_done_marker"), host_kind=host_kind)
        tail = last_assistant_text(doc, state.prompt, host_kind=host_kind) if state.prompt is not None else ""
        state = refine_state(state, tail, self.cfg.get("goal_done_marker"))
        state = apply_current_errors(doc, state)
        pct_limit = int(self.cfg.get("handover_context_pct", 0) or 0)
        if pct_limit > 0 and state.context_pct is not None and state.context_pct >= pct_limit and not state.context_phrase:
            state.context_phrase = f"Context window {state.context_pct}% used (>= {pct_limit}%)"
        if (host_kind == "chatgpt" and state.prompt is None and not state.busy
                and state.approve is None and state.resume is None and state.retry is None
                and not self.cfg.get("dry_run") and not self.guard.user_busy()):
            dismiss_btn = button_by_names([n for n in doc.walk()], CHATGPT_POPUP_DISMISS_NAMES)
            if dismiss_btn is not None:
                try:
                    self.ui.click(dismiss_btn, lock_focus=True)
                    self.log(f"Dismissed ChatGPT / Dots popup notice ({dismiss_btn.name}).")
                    return
                except Exception:
                    pass
        action, target = decide_action(state, self.cfg)
        self._note_activity(state, tail)
        if not self._workspace_ok(state):
            ws_seen = state.workspace or self._window_title(self.hwnd) or "unknown"
            self._release_slot()
            self.busy_since = None
            if self._headless_ready():
                self._tick_headless(f"active={ws_seen}")
                return
            if self.wrong_workspace_logged != ws_seen:
                self.wrong_workspace_logged = ws_seen
                self.log("Bound project %r inactive (active=%r); holding actions until switched back." % (self.cfg.get("project_name"), ws_seen), "warn")
            self.emit("status", dict(action="wrong_project", busy=state.busy, limit=f"Bound: {self.cfg.get('project_name')} (seeing: {ws_seen[:30]})", reset=None))
            return
        self.wrong_workspace_logged = None
        self._headless_last_note = ""
        if state.auth_error and not state.busy:
            self.log("Authentication/permission error; fix provider credentials or access manually.", "warn")
            self._stop_watching()
            return
        if self.pending_send:
            if self.pending_since is not None and time.monotonic() - self.pending_since >= self.cfg.get("send_ack_timeout_s", 120):
                self.log("Continuation acknowledgement timed out; clearing pending flag to re-check composer state.", "warn")
                self.pending_send = False
                self.pending_since = None
            return
        self.emit("status", dict(
            action=action, busy=state.busy, limit=state.limit_phrase,
            reset=str(state.limit_reset) if state.limit_reset else None,
            context=state.context_phrase))
        decision = goal_decision(
            self.cfg.get("goal", ""),
            state.goal_done and self.goal_acknowledged and not (state.busy or state.retry or state.resume or state.approve or state.limit_phrase or state.context_phrase or state.auth_error),
            self.goal_sends,
            self.cfg.get("goal_max_sends", 30),
            unlimited=unlimited,
        )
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
            if host_kind != "chatgpt":
                try:
                    _SLOT_GATE.acquire(os.getpid(), self.hwnd, max_slots=int(self.cfg.get("max_concurrent_requests", 2)))
                except Exception:
                    pass
            now_mono = time.monotonic()
            if self.busy_since is None or tail != self.busy_tail:
                self.busy_since = now_mono
                self.busy_tail = tail
            max_busy = int(self.cfg.get("max_busy_minutes", 0) or 0)
            if max_busy > 0 and (now_mono - self.busy_since) >= max_busy * 60:
                stop_names = (CHATGPT_STOP_NAMES if host_kind == "chatgpt" else {"stop agent", "stop task", "stop"})
                stop_btn = button_by_names(
                    [n for n in doc.walk() if in_active_pane(n, active_chat_left(state.prompt))],
                    stop_names,
                )
                if stop_btn is not None:
                    self.log("Task stalled busy for %d min (ctx=%s%%); stopping turn to unstick." % (
                        max_busy, state.context_pct if state.context_pct is not None else "?"), "warn")
                    try:
                        self.ui.click(stop_btn)
                        self.busy_since = None
                    except RuntimeError as exc:
                        self._log_headless_throttled("ui_stop_blocked", f"UI stall stop deferred ({exc}); delegating to headless.", interval_s=60.0)
                        self.busy_since = now_mono - max_busy * 60 + 60
                        if self._headless_ready():
                            self._release_slot()
                            self._tick_headless("ui_stalled")
            return
        self.busy_since = None
        self.busy_tail = ""
        if not self.pending_send:
            self._release_slot()
        if not self._ram_allows_action() and action in ("send",) and not state.approve and not state.resume:
            self._run_supervisor_maintenance(force_cleanup=True)
            if not self._ram_allows_action():
                self.emit("status", dict(action="ram_wait", busy=False, limit=f"Free RAM {self.free_ram_mib} MiB — waiting", reset=None))
                return
        sends_cap = int(self.cfg.get("handover_after_sends", 0) or 0)
        prompt_cap_hit = bool(self.cfg.get("auto_handover") and sends_cap > 0 and self.chat_sends >= sends_cap and not state.busy and not self.pending_send)
        if (state.context_phrase or prompt_cap_hit) and not state.limit_phrase and not state.approve:
            if self.cfg.get("auto_handover") and not self.handover_active:
                if time.monotonic() < self.focus_retry_at:
                    return
                if prompt_cap_hit and not state.context_phrase:
                    state.context_phrase = f"Prompt cap reached ({self.chat_sends}/{sends_cap} prompts in current chat)"
                self._handover(state)
            else:
                self.log("Context exhausted; enable tested handover or recover manually.", "warn")
                self._stop_watching()
            return
        if action in ("resume", "retry", "send") and not self.cfg.get("dry_run") and host_kind != "chatgpt":
            max_slots = int(self.cfg.get("max_concurrent_requests", 2))
            ok_slot, active_cnt = _SLOT_GATE.acquire(os.getpid(), self.hwnd, max_slots=max_slots)
            if not ok_slot:
                now_m = time.monotonic()
                if now_m - getattr(self, "_last_slot_warn_at", 0.0) >= 60.0:
                    self._last_slot_warn_at = now_m
                    self.log(f"{active_cnt}/{max_slots} concurrent LLM request slots active; staggering next turn.")
                self.emit("status", dict(action="slot_wait", busy=False, limit=f"{active_cnt}/{max_slots} LLM slots busy", reset=None))
                return
        if action == "resume":
            self.log('Clicking "Resume Task".')
            self.ui.click(target)
        elif action == "approve":
            self.log('Clicking "Approve" on a permission prompt.')
            self.ui.click(target)
        elif action == "retry":
            self._handle_retry(target, state)
        elif action == "wait_limit":
            self._handle_limit(state)
        elif action == "send":
            self._handle_send(state)

    def _handle_retry(self, button, state=None):
        now = time.monotonic()
        if now < self.retry_wait_until:
            return
        if state is not None and getattr(state, "network_error", False):
            if self.cfg.get("network_probe_on_error", True) and not is_network_reachable():
                self.log("Network error detected and offline; waiting for connectivity before clicking Retry.")
                self.retry_wait_until = now + max(15, min(int(self.cfg.get("network_retry_wait_s", 30)), 60))
                self.emit("status", dict(action="network_wait", busy=False, limit="Network offline — waiting", reset=None))
                return
            max_net = int(self.cfg.get("max_network_retries", 120))
            if self.network_retry_count >= max_net:
                if self.cfg.get("stop_on_network_cap", False):
                    self.log("Network retry cap (%d) reached; stopping." % max_net, "warn")
                    self._stop_watching()
                    return
                cooldown = max(120, int(self.cfg.get("retry_wait_s", 600)))
                self.retry_wait_until = now + cooldown
                self.network_retry_count = max(0, max_net - 5)
                self.log("Network retry cap (%d) reached; cooling down %ds and keeping watcher alive." % (max_net, cooldown), "warn")
                self.emit("status", dict(action="network_wait", busy=False, limit="Network cooldown — retrying", reset=None))
                return
            self.log("Network error with Retry button; clicking Retry (%d/%d)." % (self.network_retry_count + 1, max_net))
            self.ui.click(button)
            self.network_retry_count += 1
            base_wait = int(self.cfg.get("network_retry_wait_s", 30))
            wait = min(base_wait * min(self.network_retry_count, 8), int(self.cfg.get("retry_wait_s", 600)))
            self.retry_wait_until = now + wait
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
        unlimited = self._is_unlimited()
        first_seen = self.limit_seen_at is None
        if first_seen:
            self.limit_seen_at = now
        if self.reset_at is None:
            if not unlimited and self.cfg.get("freeinference_daily_reset") and re.search(r"daily cost quota exceeded|daily quota exceeded|daily_quota_exceeded", state.limit_phrase or "", re.I):
                utc = dt.datetime.now(dt.timezone.utc)
                self.reset_at = (utc + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).astimezone().replace(tzinfo=None)
            else:
                self.reset_at = state.limit_reset
        if first_seen:
            if self.reset_at is not None:
                self.log(f"Usage/dots limit detected; pausing until {self.reset_at:%Y-%m-%d %H:%M} reset.", "warn")
            else:
                self.log("Usage/dots limit detected; waiting for cooldown/reset.", "warn")
        if self.cfg.get("stop_on_limit"):
            self.log("Quota/limit reached with stop_on_limit enabled; stopping watcher cleanly.", "warn")
            self.goal_acknowledged = True
            self.emit("status", dict(action="limit_stopped", busy=False, limit=(state.limit_phrase or "quota reached")[:60], reset=str(self.reset_at) if self.reset_at else None))
            self._stop_watching()
            return
        if self.reset_at is None:
            if unlimited:
                # ChatGPT/Dots unlimited: avoid stopping on ambiguous/quoted limit notices; cool down and retry.
                wait_min = min(5, max(1, int(self.cfg.get("max_unknown_limit_minutes", 30))))
                if now - self.limit_seen_at >= dt.timedelta(minutes=wait_min):
                    self.limit_phrase = self.limit_reset = self.reset_at = self.limit_seen_at = None
                    if state.retry is not None and self.cfg.get("auto_retry"):
                        self._handle_retry(state.retry, state)
                    elif not state.approve and not state.resume and state.prompt:
                        self._send_resume_message()
            elif now - self.limit_seen_at >= dt.timedelta(minutes=self.cfg.get("max_unknown_limit_minutes", 30)):
                self.log("Limit reset unknown; stopping instead of retrying blindly.", "warn")
                self._stop_watching()
        elif now >= self.reset_at + dt.timedelta(seconds=self.cfg.get("send_delay_after_reset_s", 60)):
            if state.retry is not None and self.cfg.get("auto_retry"):
                self._handle_retry(state.retry, state)
            elif not state.approve and not state.resume and state.prompt:
                self._send_resume_message()

    def _handle_send(self, state):
        now = time.monotonic()
        quiet_s = int(self.cfg.get("idle_quiet_s", 180) or 0)
        if self.idle_since is None:
            self.idle_since = now
            if quiet_s > 0:
                self.log(f"Task idle; waiting {quiet_s} s before sending continue message.")
        manual = bool(getattr(self, "manual_send_pending", False))
        ready = manual or (now - self.idle_since >= quiet_s)
        if now >= self.focus_retry_at and ready:
            if manual:
                self.log("Retrying queued manual resume message.")
            else:
                self.log(f"Task idle for {quiet_s} s; sending the continue message.")
            self._send_message()
        elif ready and now < self.focus_retry_at:
            wait_s = max(1, int(self.focus_retry_at - now + 0.999))
            self.emit("status", dict(action="focus_retry", busy=False, limit=f"retrying in {wait_s}s", reset=None))
        else:
            rem_s = max(0, int(quiet_s - (now - self.idle_since) + 0.999))
            self.emit("status", dict(action="send", busy=False, limit=f"in {rem_s}s", reset=None))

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
            mode = str(self.cfg.get("host_mode") or "auto").strip().casefold()
            host_kind = self._host_kind()
            if self.hwnd and host_mode_mismatch(mode, host_kind):
                raise BeforeWriteDeferred(f"Refusing send into mismatched host ({host_kind} != {mode})")
            root = self.ui.snapshot()
            doc = self.ui.webview_root(root)
            state = read_state(doc, host_kind=host_kind) if doc is not None else WebviewState()
        except Exception as exc:
            self.log(f"Cannot read the window: {exc}", "warn")
            return
        if state.approve is not None or state.resume is not None or state.retry is not None:
            self.log("A button is pending; use Resume now only for idle chats.", "warn")
            return
        self.manual_send_pending = True
        self.focus_retry_at = 0.0
        self.guard.mark_own_input(hold_s=4.0)
        self.log("Manual resume: sending the message.")
        self._send_message()

    def _send_message(self):
        if time.monotonic() < self.focus_retry_at:
            return False
        if self.cfg.get("network_probe_on_send") and not self.cfg.get("dry_run") and not is_network_reachable():
            self.focus_retry_at = time.monotonic() + 20
            self.log("Network offline; deferring start/continue send until connectivity returns.")
            self.emit("status", dict(action="network_wait", busy=False, limit="Network offline — waiting", reset=None))
            return False
        try:
            mode = str(self.cfg.get("host_mode") or "auto").strip().casefold()
            host_kind = self._host_kind()
            if self.hwnd and host_mode_mismatch(mode, host_kind):
                raise BeforeWriteDeferred(f"Refusing send into mismatched host ({host_kind} != {mode})")
            root = self.ui.snapshot()
            doc = self.ui.webview_root(root)
            if doc is None:
                raise RuntimeError("ChatGPT/Dots view not found" if host_kind == "chatgpt" else "Cline webview not found")
            state = read_state(doc, self.cfg.get("goal_done_marker"), host_kind=host_kind)
            if not self._workspace_ok(state):
                raise BeforeWriteDeferred("Bound project workspace not active")
            if state.busy and not self.pending_send and not (state.approve or state.resume or state.retry):
                self.idle_since = None
                self.manual_send_pending = False
                self.emit("status", dict(action="busy", busy=True, limit=None, reset=None))
                return False
            if not self._ram_allows_action():
                self._run_supervisor_maintenance(force_cleanup=True)
                if not self._ram_allows_action():
                    self.emit("status", dict(action="ram_wait", busy=False, limit=f"Free RAM {self.free_ram_mib} MiB — waiting", reset=None))
                    return False
            self._run_supervisor_maintenance(force_cleanup=False)
            sup_note, goal_done_ext = self._collect_supervisor_guidance(last_assistant_text(doc, state.prompt, host_kind=host_kind))
            if goal_done_ext:
                self.log("Supervisor verified goal already reached; stopping watcher cleanly.")
                self._stop_watching()
                return False
            send_blockers = [
                label for cond, label in (
                    (state.prompt is None, "prompt=None"),
                    (state.busy, "busy=True"),
                    (state.approve, "approve=True"),
                    (state.resume, "resume=True"),
                    (state.retry, "retry=True"),
                    (self.pending_send, "pending_send=True"),
                    (not self.claim, "claim=None"),
                    (self._stop_event.is_set(), "stopped=True"),
                    (not self.cmds.empty(), "ctrl_cmd_pending=True"),
                ) if cond
            ]
            if send_blockers:
                raise RuntimeError("Composer unavailable, busy or previous send unconfirmed (%s)" % ", ".join(send_blockers))
            message = self.cfg.get("message", "")
            if sup_note:
                message = sup_note + "\n\n" + message
            if self.cfg.get("goal") and not self.goal_sent:
                message = ("Work toward this goal: %s\nWhen the goal is fully reached, "
                           "end your message with exactly: %s\n\n%s"
                           % (self.cfg["goal"],
                              self.cfg.get("goal_done_marker", "GOAL REACHED"), message))
            if not self.cfg.get("dry_run"):
                self.pending_tail = last_assistant_text(doc, state.prompt, host_kind=host_kind)
                self.goal_acknowledged = False
                self.pending_since = time.monotonic()
                self.pending_send = True
            self.ui.send(state.prompt, message)
            if host_kind == "chatgpt" and not self.cfg.get("dry_run"):
                cleared = False
                for _ in range(6):
                    cur_v = self.ui._value(state.prompt)
                    if cur_v is None or is_composer_empty(cur_v, host_kind=host_kind):
                        cleared = True
                        break
                    time.sleep(0.25)
                if not cleared:
                    send_btn = getattr(state, "send", None)
                    try:
                        fresh_doc = self.ui.webview_root(self.ui.snapshot())
                        if fresh_doc is not None:
                            fresh_state = read_state(fresh_doc, host_kind=host_kind)
                            if fresh_state.busy or fresh_state.prompt is None:
                                cleared = True
                            elif getattr(fresh_state, "send", None) is not None:
                                send_btn = fresh_state.send
                    except Exception:
                        pass
                    if not cleared and send_btn is not None:
                        try:
                            self.ui.click(send_btn, lock_focus=True)
                        except Exception:
                            pass
                        for _ in range(6):
                            try:
                                fresh_doc2 = self.ui.webview_root(self.ui.snapshot())
                                fresh_st2 = read_state(fresh_doc2, host_kind=host_kind) if fresh_doc2 is not None else None
                            except Exception:
                                fresh_st2 = None
                            cur_v = self.ui._value(fresh_st2.prompt) if (fresh_st2 and fresh_st2.prompt is not None) else self.ui._value(state.prompt)
                            if (fresh_st2 and fresh_st2.busy) or cur_v is None or is_composer_empty(cur_v, host_kind=host_kind):
                                cleared = True
                                break
                            time.sleep(0.25)
                    elif not cleared and send_btn is None:
                        cur_v = self.ui._value(state.prompt)
                        if cur_v is None or is_composer_empty(cur_v, host_kind=host_kind):
                            cleared = True
                if not cleared:
                    raise BeforeWriteDeferred("Composer still holds unsent draft after Enter/Send; retrying cleanly")
            self.focus_deferrals = 0
            self.focus_retry_at = 0.0
            self.manual_send_pending = False
            self.goal_sent = True
            self.goal_sends += 1
            self.chat_sends += 1
            self.idle_since = None
            self.retry_count = 0
            self.network_retry_count = 0
            self.emit("status", dict(action="sent", busy=False, limit=None, reset=None))
            self.log("Message sent (%d under the current goal)." % self.goal_sends)
            return True
        except UserBusyDeferred as exc:
            self.pending_send = False
            self.pending_since = None
            self.focus_retry_at = time.monotonic() + 15
            self.next_scan = min(getattr(self, "next_scan", 0.0) or self.focus_retry_at, self.focus_retry_at + 0.25)
            self.log("Send deferred safely (focus cap preserved): %s" % exc)
            self.emit("status", dict(action="focus_retry", busy=False, limit=None, reset=None))
            return False
        except BeforeWriteDeferred as exc:
            self.pending_send = False
            self.pending_since = None
            self.focus_deferrals += 1
            self.focus_retry_at = time.monotonic() + 15
            max_focus = int(self.cfg.get("max_focus_deferrals", 3))
            self.log("Send deferred before writing (%d/%d): %s" % (self.focus_deferrals, max_focus, exc), "warn")
            if self.focus_deferrals >= max_focus:
                if self._headless_ready():
                    self.log("UI focus blocked (%d/%d: %s); switching cleanly to headless instead of stopping." % (self.focus_deferrals, max_focus, exc), "warn")
                    self.focus_deferrals = 0
                    self.focus_retry_at = time.monotonic() + 30
                    self._release_slot()
                    self._tick_headless("focus_blocked")
                elif self._is_unlimited():
                    self.log("Focus retry cap reached on unlimited ChatGPT/Dots; backing off 60s instead of stopping.", "warn")
                    self.focus_deferrals = 0
                    self.focus_retry_at = time.monotonic() + 60
                    self.emit("status", dict(action="focus_retry", busy=False, limit="backoff 60s", reset=None))
                else:
                    self.log("Focus retry cap reached; select the intended chat and restart.", "warn")
                    self._stop_watching()
            else:
                self.emit("status", dict(action="focus_retry", busy=False, limit=None, reset=None))
            self.next_scan = min(getattr(self, "next_scan", 0.0) or self.focus_retry_at, self.focus_retry_at + 0.25)
            return False
        except RuntimeError as exc:
            self.log(f"Send failed: {exc}", "warn")
        except Exception as exc:
            self.log(f"Send failed: {exc!r}", "warn")
        if self.pending_send:
            self.log("Send outcome uncertain; inspect the composer/session before restarting.", "warn")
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
        navigated = False
        summary_send_bumped = False
        def cancelled():
            return (self._stop_event.is_set() or not self.cmds.empty() or
                    (self.run_deadline is not None and time.monotonic() >= self.run_deadline))
        try:
            host_kind = self._host_kind()
            doc = self.ui.webview_root(self.ui.snapshot())
            if doc is None or cancelled():
                raise RuntimeError("Handover target unavailable")
            st = read_state(doc, host_kind=host_kind)
            if not self._workspace_ok(st):
                raise RuntimeError("Handover target outside bound project")
            old_tail = last_assistant_text(doc, st.prompt, host_kind=host_kind)
            st = refine_state(st, old_tail)
            st = apply_current_errors(doc, st)
            pct_limit = int(self.cfg.get("handover_context_pct", 0) or 0)
            if pct_limit > 0 and st.context_pct is not None and st.context_pct >= pct_limit and not st.context_phrase:
                st.context_phrase = f"Context window {st.context_pct}% used (>= {pct_limit}%)"
            sends_cap = int(self.cfg.get("handover_after_sends", 0) or 0)
            if sends_cap > 0 and self.chat_sends >= sends_cap and not st.context_phrase:
                st.context_phrase = f"Prompt cap reached ({self.chat_sends}/{sends_cap} prompts in current chat)"
            if st.busy or st.approve or st.limit_phrase or st.auth_error or not st.context_phrase:
                raise RuntimeError("Context recovery state changed")
            checkpoint = read_checkpoint(self.cfg.get("handover_checkpoint_path", ""))
            prefer_fresh = bool(self.cfg.get("prefer_fresh_handover", True))
            handover = "" if (prefer_fresh and not st.retry and not st.resume and st.prompt) else checkpoint
            if not handover:
                # A hard-rejected prompt cannot reliably generate another prompt.
                if st.retry or st.resume or not st.prompt:
                    handover = checkpoint
                if not handover:
                    if st.retry or st.resume or not st.prompt:
                        raise RuntimeError("Hard overflow: configure a sanitized checkpoint before rollover")
                    if not self._is_unlimited() and self.goal_sends + 2 > self.cfg.get("goal_max_sends", 30):
                        raise RuntimeError("Insufficient send budget for summary and rollover")
                    self.goal_sends += 1
                    summary_send_bumped = True
                    self.ui.send(st.prompt, self.cfg.get("handover_request_text", ""))
                    deadline = time.monotonic() + self.cfg.get("handover_max_wait_s", 300)
                    while time.monotonic() < deadline and not cancelled():
                        if self._stop_event.wait(1) or cancelled():
                            break
                        doc = self.ui.webview_root(self.ui.snapshot())
                        if doc is None:
                            continue
                        st = read_state(doc, host_kind=host_kind)
                        tail = last_assistant_text(doc, st.prompt, host_kind=host_kind)
                        st = apply_current_errors(doc, refine_state(st, tail))
                        if st.retry or st.resume or st.limit_phrase or st.approve or st.auth_error:
                            break
                        if tail and tail != old_tail and st.handover_ready and not st.busy:
                            handover = tail
                            break
            if (not handover or cancelled()) and not cancelled() and checkpoint:
                handover = checkpoint
            if cancelled() or not handover:
                raise RuntimeError("No fresh handover available; old chat retained")
            # Re-read immediately before navigation; require evidence of old turns.
            doc = self.ui.webview_root(self.ui.snapshot())
            st = read_state(doc, host_kind=host_kind) if doc is not None else WebviewState()
            if doc is None or not assistant_anchors(doc, active_chat_left(st.prompt), host_kind=host_kind):
                raise RuntimeError("Cannot establish the old conversation identity")
            st = apply_current_errors(doc, st)
            if st.busy or st.approve or st.limit_phrase or st.auth_error or cancelled() or not self._workspace_ok(st):
                raise RuntimeError("Conversation no longer safe to leave")
            new_btn = find_new_session_button(doc, active_chat_left(st.prompt), host_kind=host_kind)
            if new_btn is None:
                raise RuntimeError("Unique New session button not found")
            self.ui.click(new_btn)
            navigated = True
            self.handover_count += 1
            deadline = time.monotonic() + self.cfg.get("new_session_wait_s", 20)
            fresh = None
            consecutive = 0
            while time.monotonic() < deadline and not cancelled():
                if self._stop_event.wait(0.5) or cancelled():
                    break
                candidate = self.ui.webview_root(self.ui.snapshot())
                if candidate is None:
                    consecutive = 0
                    continue
                st = apply_current_errors(candidate, read_state(candidate, host_kind=host_kind))
                if self._workspace_ok(st) and fresh_session_candidate(candidate, st, self.ui._value(st.prompt) if st.prompt else None, host_kind=host_kind):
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
            self.goal_sends += 1
            for _retry in range(6):
                try:
                    self.ui.send(fresh.prompt, message)
                    break
                except UserBusyDeferred:
                    if _retry >= 5 or self._stop_event.wait(2) or cancelled():
                        raise
            self.goal_sent = True
            self.chat_sends = 0
            self._stalled_tail_hash = ""
            self._stalled_tail_repeats = 0
            self.idle_since = None
            self.reset_at = self.limit_seen_at = None
            self.log("Handover sent after two fresh-chat checks; awaiting acknowledgement.")
        except BeforeWriteDeferred as exc:
            if not navigated:
                self.handover_attempts = max(0, self.handover_attempts - 1)
                if summary_send_bumped:
                    self.goal_sends = max(0, self.goal_sends - 1)
                self.focus_retry_at = time.monotonic() + 15
                self.log("Handover deferred before rollover (%s): %s" % (type(exc).__name__, exc))
                self.emit("status", dict(action="focus_retry", busy=False, limit=None, reset=None))
            else:
                self.pending_send = False
                self.pending_since = None
                self.log("Handover stopped: %s" % type(exc).__name__, "warn")
                self._stop_watching()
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
            self.manual_send_pending = False
        if self.pending_send and (state.busy or state.retry or state.resume or state.limit_phrase or state.context_phrase or state.auth_error or (tail and tail != self.pending_tail)):
            self.pending_send = False
            self.pending_since = None
            self.goal_acknowledged = bool(tail and tail != self.pending_tail and not (state.retry or state.limit_phrase or state.context_phrase))
        elif self.goal_sent and tail and tail != self.pending_tail and not (state.retry or state.limit_phrase or state.context_phrase):
            self.goal_acknowledged = True
        if not state.retry and not state.limit_phrase:
            self.retry_count = 0
            self.network_retry_count = 0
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
        self.geometry("620x890")
        self.minsize(520, 700)
        self.worker = MonitorWorker(queue.Queue(), cfg)
        self.windows = []
        self._autostart_pending = bool(cfg.get("_cli_autostart") or cfg.get("auto_start"))
        self._cline_expected_active = False
        self._cline_user_stopped = False
        self._cline_last_hwnd = None
        self._cline_last_action = "stopped"
        self._cline_repair_at = 0.0
        self._last_night_hb_at = 0.0
        self._last_dots_scan_at = 0.0
        self._guardian_proc = None
        self._user_closing = False
        self.dots_panel = None
        self.notebook = None
        self.tab_cline = None
        self.tab_dots = None
        self.night_mode_var = tk.BooleanVar(value=bool(cfg.get("night_mode", False)))
        self.night_status_var = tk.StringVar(
            value="Night Mode ON (self-repair active)" if self.night_mode_var.get() else "Night Mode OFF"
        )
        self._build()
        self.report_callback_exception = self._on_tk_callback_exception
        self.worker.start()
        self.resources = None
        if cfg.get("monitor_chrome", True):
            self.resources = ResourceMonitor(self.worker.emit, cfg.get("resource_interval_s", 30),
                                             cfg.get("minimum_free_ram_mib", 1200),
                                             warning_text=self._ram_warning_text())
            self.resources.start()
        if self.night_mode_var.get():
            self._arm_night_mode(log_msg=False)
        self.after(200, self._poll)

    def _on_tk_callback_exception(self, exc_type, exc_val, exc_tb):
        import traceback
        try:
            err = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))[-400:]
            self._append_log(f"UI error recovered: {exc_type.__name__}: {exc_val}", "warn")
            self.worker.log(f"Tk callback exception: {err}", "bad")
        except Exception:
            pass

    def _append_log(self, line, level="info"):
        if getattr(self, "log_box", None) is None:
            return
        self.log_box.insert("end", line)
        if self.log_box.size() > 500:
            self.log_box.delete(0)
        self.log_box.see("end")

    def select_tab(self, tab_name):
        if not self.notebook:
            return
        t = str(tab_name or "").strip().casefold()
        if t in ("dots", "chatgpt", "1") and self.tab_dots is not None:
            self.notebook.select(self.tab_dots)
        elif self.tab_cline is not None:
            self.notebook.select(self.tab_cline)

    def _active_tab_name(self):
        try:
            if self.notebook and self.tab_dots is not None and str(self.notebook.select()) == str(self.tab_dots):
                return "dots"
        except Exception:
            pass
        return "cline"

    def _write_night_heartbeat(self, user_stopped=False):
        try:
            import dots_and_night as dn
        except Exception:
            return
        st_path = dn.night_state_path(BASE_DIR)
        if not self.night_mode_var.get() and not os.path.exists(st_path):
            return
        prev = dn.read_night_state(st_path)
        prev.update({
            "night_mode": bool(self.night_mode_var.get()),
            "user_stopped": bool(user_stopped),
            "pid": int(os.getpid()),
            "config_path": os.path.abspath(CONFIG_PATH),
            "active_tab": self._active_tab_name(),
            "active_cline": bool(self._cline_expected_active and not self._cline_user_stopped),
            "active_cline_hwnd": self._cline_last_hwnd,
            "active_dots_lanes": self.dots_panel.active_lane_ids() if self.dots_panel else [],
            "dots_hwnds": self.dots_panel.lane_hwnd_map() if self.dots_panel else {},
            "heartbeat_at": time.time(),
        })
        dn.write_night_state(st_path, prev)

    def _arm_night_mode(self, log_msg=True):
        self.cfg["night_mode"] = True
        save_config(self.cfg)
        self._write_night_heartbeat(user_stopped=False)
        self.night_status_var.set("Night Mode ON (auto-repair & guardian armed)")
        self._ensure_night_guardian()
        if log_msg:
            self._append_log("[NIGHT-MODE] Self-repair armed (workers + external guardian).")

    def _disarm_night_mode(self, log_msg=True):
        self.cfg["night_mode"] = False
        save_config(self.cfg)
        self._cline_repair_at = 0.0
        self._write_night_heartbeat(user_stopped=True)
        self.night_status_var.set("Night Mode OFF")
        if self._guardian_proc is not None:
            try:
                if self._guardian_proc.poll() is None:
                    self._guardian_proc.terminate()
            except Exception:
                pass
            self._guardian_proc = None
        if log_msg:
            self._append_log("[NIGHT-MODE] Self-repair turned OFF.")

    def _toggle_night_mode(self):
        if self.night_mode_var.get():
            self._arm_night_mode(log_msg=True)
        else:
            self._disarm_night_mode(log_msg=True)

    def _ensure_night_guardian(self):
        if not self.night_mode_var.get() or self.cfg.get("_disable_guardian_spawn"):
            return
        if self._guardian_proc is not None and self._guardian_proc.poll() is None:
            return
        try:
            import dots_and_night as dn
            self._guardian_proc = dn.spawn_night_guardian(
                os.path.abspath(__file__), os.path.abspath(CONFIG_PATH), BASE_DIR, target_pid=os.getpid()
            )
        except Exception as exc:
            self._append_log(f"[NIGHT-MODE] Could not start external guardian: {exc}", "warn")

    def _ram_warning_text(self):
        if self.worker._host_kind() == "chatgpt":
            return "Sustained low RAM on host (pause_on_low_ram is OFF; ChatGPT / Dots watcher keeps running). Close unused apps if sluggish."
        return None

    def _build(self):
        import dots_and_night as dn
        try:
            style = ttk.Style(self)
            style.configure("TNotebook", background=DARK_BG, borderwidth=0)
            style.configure("TNotebook.Tab", padding=(12, 4))
        except Exception:
            pass

        pad = dict(padx=10, pady=4)
        night_bar = tk.Frame(self, bg="#25272c")
        night_bar.pack(fill="x", padx=8, pady=(6, 2))
        self.night_mode_btn = ttk.Checkbutton(
            night_bar,
            text="Night Mode (Self-repair crashed UI & workers)",
            variable=self.night_mode_var,
            onvalue=True,
            offvalue=False,
            command=self._toggle_night_mode,
        )
        self.night_mode_btn.pack(side="left", padx=6, pady=3)
        tk.Label(night_bar, textvariable=self.night_status_var, bg="#25272c", fg=ACCENT).pack(side="right", padx=6)

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=6, pady=2)
        self.tab_cline = tk.Frame(self.notebook, bg=DARK_BG)
        self.tab_dots = tk.Frame(self.notebook, bg=DARK_BG)
        self.notebook.add(self.tab_cline, text="Cline")
        self.notebook.add(self.tab_dots, text="Dots (1 Dot · 20m)")

        parent = self.tab_cline
        top = tk.Frame(parent, bg=DARK_BG)
        top.pack(fill="x", **pad)
        tk.Label(top, text="App window:", bg=DARK_BG, fg=DARK_FG).pack(side="left")
        self.window_var = tk.StringVar()
        self.window_box = ttk.Combobox(top, textvariable=self.window_var, width=42, state="readonly")
        self.window_box.pack(side="left", padx=6)
        tk.Button(top, text="Refresh", bg="#2b2d31", fg=DARK_FG,
                  command=self.refresh_windows).pack(side="left")

        self.status_var = tk.StringVar(value="IDLE — pick a window and press Start")
        tk.Label(parent, textvariable=self.status_var, bg=DARK_BG, fg=ACCENT,
                 wraplength=390, justify="left").pack(fill="x", **pad)

        self.resource_var = tk.StringVar(value="Chrome/RAM: awaiting sample" if self.cfg.get("monitor_chrome", True) else "Chrome/RAM monitoring disabled")
        self.resource_label = tk.Label(parent, textvariable=self.resource_var, bg=DARK_BG, fg=DARK_FG,
                                       wraplength=470, justify="left")
        self.resource_label.pack(fill="x", **pad)
        self.resource_details_var = tk.StringVar(value="")
        tk.Label(parent, textvariable=self.resource_details_var, bg=DARK_BG, fg=DARK_FG,
                 wraplength=510, justify="left").pack(fill="x", **pad)
        self.clock_var = tk.StringVar(value="")
        tk.Label(parent, textvariable=self.clock_var, bg=DARK_BG, fg=DARK_FG,
                 font=("Segoe UI", 22, "bold")).pack(pady=4)

        buttons = tk.Frame(parent, bg=DARK_BG)
        buttons.pack(**pad)
        tk.Button(buttons, text="Start", width=10, bg="#235543", fg="white",
                  command=self._start_selected).pack(side="left", padx=4)
        tk.Button(buttons, text="Stop", width=10, bg="#5a2323", fg="white",
                  command=self._stop_cline_clicked).pack(side="left", padx=4)
        tk.Button(buttons, text="Resume now…", width=14, bg="#2b2d31", fg=DARK_FG,
                  command=lambda: self.worker.command("send_now")).pack(side="left", padx=4)

        app_buttons = tk.Frame(parent, bg=DARK_BG)
        app_buttons.pack(fill="x", padx=10, pady=(0, 4))
        tk.Button(app_buttons, text="Open Cline", bg="#1f3b5c", fg="white",
                  command=self._open_cline_clicked).pack(side="left", fill="x", expand=True, padx=(0, 4))
        tk.Button(app_buttons, text="Open ChatGPT/Dot", bg="#1d4d6b", fg="white",
                  command=self._open_chatgpt_clicked).pack(side="left", fill="x", expand=True, padx=(0, 4))
        tk.Button(app_buttons, text="Close Apps", bg="#5a2323", fg="white",
                  command=self._close_apps_clicked).pack(side="left", fill="x", expand=True)

        options = tk.LabelFrame(parent, text="Options", bg=DARK_BG, fg=DARK_FG)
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

        tk.Label(parent, text="Goal (sent with the first message; empty = no goal):",
                 bg=DARK_BG, fg=DARK_FG).pack(anchor="w", **pad)
        self.goal_var = tk.StringVar(value=self.cfg.get("goal", ""))
        tk.Entry(parent, textvariable=self.goal_var, bg="#2b2d31", fg=DARK_FG,
                 insertbackground=DARK_FG).pack(fill="x", padx=10)
        self.goal_var.trace_add("write", lambda *_: self._save_options())
        settings = tk.Frame(parent, bg=DARK_BG)
        settings.pack(fill="x", padx=10, pady=4)
        tk.Button(settings, text="15-hour preset", bg="#235543", fg="white",
                  command=self._long_run_preset).pack(side="left", fill="x", expand=True, padx=(0,4))
        tk.Button(settings, text="ChatGPT / Dots (20m)", bg="#1d4d6b", fg="white",
                  command=self._chatgpt_dots_preset).pack(side="left", fill="x", expand=True, padx=(0,4))
        tk.Button(settings, text="Night / model settings", bg="#2b2d31", fg=DARK_FG,
                  command=self._night_settings).pack(side="left", fill="x", expand=True)
        self.run_settings_var = tk.StringVar()
        tk.Label(parent, textvariable=self.run_settings_var, bg=DARK_BG, fg=DARK_FG,
                 wraplength=540, justify="left").pack(fill="x", padx=10)
        self._show_run_settings()

        tk.Label(parent, text="Message to send:", bg=DARK_BG, fg=DARK_FG).pack(anchor="w", **pad)
        self.message_box = tk.Text(parent, height=3, bg="#2b2d31", fg=DARK_FG,
                                   insertbackground=DARK_FG, wrap="word")
        self.message_box.insert("1.0", self.cfg.get("message", ""))
        self.message_box.pack(fill="x", padx=10)
        self.message_box.bind("<KeyRelease>", lambda _e: self._save_options())

        self.dots_panel = dn.DotsPanel(self.tab_dots, self, sys.modules[__name__])
        if self.cfg.get("_cli_tab") or self.cfg.get("host_mode") == "chatgpt":
            self.select_tab(self.cfg.get("_cli_tab") or "dots")

        tk.Label(self, text="Log:", bg=DARK_BG, fg=DARK_FG).pack(anchor="w", **pad)
        self.log_box = tk.Listbox(self, bg="#151619", fg=DARK_FG, height=7)
        self.log_box.pack(fill="x", padx=10, pady=(0, 8))

    def _stop_cline_clicked(self):
        self._cline_user_stopped = True
        self._cline_expected_active = False
        self._cline_repair_at = 0.0
        self.worker.command("stop")
        if self.night_mode_var.get():
            self._write_night_heartbeat(user_stopped=False)

    def _open_cline_clicked(self):
        ws = (self.worker._workspace_dir() if hasattr(self, "worker") else "") or self.cfg.get("workspace_dir") or r"D:\Jobscraper-next"
        try:
            ok, msg = launch_cline_app(ws)
            self._append_log(f"[APP] {msg}", "info" if ok else "warn")
            self.status_var.set(msg)
            self.after(2500, self.refresh_windows)
        except Exception as exc:
            self._append_log(f"[APP] Open Cline failed: {exc}", "warn")

    def _open_chatgpt_clicked(self):
        try:
            ok, msg = launch_chatgpt_or_dots_app()
            self._append_log(f"[APP] {msg}", "info" if ok else "warn")
            self.status_var.set(msg)
            self.after(2500, self.refresh_windows)
        except Exception as exc:
            self._append_log(f"[APP] Open ChatGPT/Dot failed: {exc}", "warn")

    def _close_apps_clicked(self):
        if self.worker.state != self.worker.IDLE:
            self._stop_cline_clicked()
        if self.dots_panel is not None:
            try:
                self.dots_panel.stop_all()
            except Exception:
                pass
        ws = (self.worker._workspace_dir() if hasattr(self, "worker") else "") or self.cfg.get("workspace_dir") or r"D:\Jobscraper-next"
        try:
            res = close_automation_apps(ws)
            cnt = len(res.get("terminated") or [])
            msg = f"Closed automation apps ({cnt} procs, stop_flag={'Y' if res.get('stop_flag_written') else 'N'})."
            self._append_log(f"[APP] {msg}")
            self.status_var.set(msg)
        except Exception as exc:
            self._append_log(f"[APP] Close Apps failed: {exc}", "warn")

    def _show_run_settings(self):
        unlimited = is_unlimited_mode(self.cfg, "chatgpt" if self.cfg.get("host_mode") == "chatgpt" else "cline")
        sends_txt = "unlimited" if unlimited else str(self.cfg["goal_max_sends"])
        run_txt = "auto-extend" if unlimited else f"{self.cfg['max_run_minutes']} min"
        mode_txt = str(self.cfg.get("host_mode") or "auto")
        self.run_settings_var.set("Mode: %s | Runtime: %s | Idle: %ds | Scan: %ds | Sends: %s | RAM warning: %d MiB" % (
            mode_txt, run_txt, self.cfg["idle_quiet_s"], self.cfg["scan_interval_s"],
            sends_txt, self.cfg["minimum_free_ram_mib"]))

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
                                                 self.cfg["minimum_free_ram_mib"],
                                                 warning_text=self._ram_warning_text())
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

    def _chatgpt_dots_preset(self):
        if self.worker.state != self.worker.IDLE:
            messagebox.showwarning("Stop first", "Stop watching before applying a preset.", parent=self)
            return
        is_default_cfg = os.path.normcase(CONFIG_PATH) == os.path.normcase(os.path.join(BASE_DIR, "cline_auto_continue_config.json"))
        proj = str(self.cfg.get("project_name") or "").strip().casefold()
        if is_default_cfg and proj:
            messagebox.showwarning(
                "Separate launcher required",
                f"This config is bound to Cline project {self.cfg.get('project_name')!r}. Launch run-chatgpt-dots.bat (--config chatgpt_dots_config.json) so ChatGPT/Dots stays isolated from Cline.",
                parent=self,
            )
            return
        if not messagebox.askyesno(
            "ChatGPT / Dots (Unlimited)",
            "Switch this watcher to ChatGPT Desktop / Codex / OpenAI Dots unlimited mode? "
            "No FreeInference quota caps, slot gates, or Cline headless fallback will apply "
            "(Idle 1200s / 20 min, Scan 30s, Auto-approve ON, RAM warning 500 MiB). "
            "Dry run starts ON; keep separate from your Jobscraper-next watcher via --config chatgpt_dots_config.json or use the Dots tab for 3 parallel lanes.",
            parent=self,
        ):
            return
        self._apply_run_options(chatgpt_dots_options(dry_run=True))
        self.status_var.set("ChatGPT / Dots unlimited preset saved (dry run ON). Select ChatGPT / Dots window and test.")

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
        payload = {**timing, "handover_checkpoint_path": checkpoint,
                   "max_run_minutes": minutes, "model_fallback_labels": models,
                   "auto_model_switch": enable, "freeinference_daily_reset": free}
        if not checkpoint:
            payload["auto_handover"] = False
        self._apply_run_options(payload)

    def _sync_option_labels(self):
        for key, button in self.option_buttons.items():
            button.configure(text=("ON  | " if self.option_vars[key].get() else "OFF | ") + self.option_labels[key])

    def _start_selected(self):
        index = self.window_box.current()
        has_win = 0 <= index < len(self.windows)
        mode = str(self.cfg.get("host_mode") or "auto").strip().casefold()
        if has_win and host_mode_mismatch(mode, host_kind_from_label(self.windows[index][1])):
            self.status_var.set(f"Refusing mismatched window for mode {mode}.")
            return
        if not has_win and not self.worker._headless_ready():
            self.status_var.set("Select a real Cline, ChatGPT, Codex, or Dots host and refresh if needed." if mode != "chatgpt" else "Open a ChatGPT / Dots window and click Refresh.")
            return
        if self.worker.state != self.worker.IDLE:
            return
        if self.option_vars["auto_handover"].get() and not self.cfg.get("prefer_fresh_handover", True) and not read_checkpoint(self.cfg["handover_checkpoint_path"]):
            self.status_var.set("Handover requires an existing sanitized checkpoint or fresh handover mode.")
            return
        self._save_options()
        sel_hwnd = self.windows[index][0] if has_win else None
        self._cline_expected_active = True
        self._cline_user_stopped = False
        self._cline_last_hwnd = sel_hwnd
        self._cline_repair_at = 0.0
        self.worker.command("select_window", sel_hwnd)
        self.worker.command("start")
        if self.night_mode_var.get():
            self._write_night_heartbeat(user_stopped=False)

    def _save_options(self):
        self._sync_option_labels()
        payload = {key: var.get() for key, var in self.option_vars.items()}
        payload["goal"] = self.goal_var.get().strip()
        payload["message"] = self.message_box.get("1.0", "end").strip() or \
            DEFAULT_CONFIG["message"]
        payload["night_mode"] = bool(self.night_mode_var.get())
        self.cfg.update(payload)
        self.worker.command("config", payload)
        save_config(self.cfg)

    def refresh_windows(self):
        self.worker.command("refresh_windows")
        if self.dots_panel is not None:
            try:
                self.dots_panel.refresh_windows()
            except Exception:
                pass

    def _poll(self):
        try:
            while True:
                kind, data = self.worker.out.get_nowait()
                if kind == "log":
                    line, level = data
                    self._append_log(line, level)
                elif kind == "windows":
                    old_index = self.window_box.current()
                    selected = self.windows[old_index][0] if 0 <= old_index < len(self.windows) else None
                    self.windows = data
                    names = ["%s [hwnd %s]" % (t[:55], h) for h, t in data]
                    self.window_box["values"] = names
                    proj = str(self.cfg.get("project_name") or "").strip().casefold()
                    mode = str(self.cfg.get("host_mode") or "auto").strip().casefold()
                    cli_hwnd = self.cfg.get("_cli_hwnd")
                    match = next((i for i, (h, _) in enumerate(data) if h == cli_hwnd), None) if cli_hwnd else None
                    if match is None:
                        match = next((i for i, (h, _) in enumerate(data) if h == selected), None)
                    if match is None and mode == "chatgpt":
                        match = next((i for i, (h, t) in enumerate(data) if host_kind_from_label(t) == "chatgpt" and not claimed(h)), None)
                    if match is None and proj and mode != "chatgpt":
                        match = next((i for i, (h, t) in enumerate(data) if proj in t.casefold() and not claimed(h)), None)
                    if match is None and mode == "cline":
                        match = next((i for i, (h, t) in enumerate(data) if host_kind_from_label(t) == "cline" and not claimed(h)), None)
                    if match is None and mode == "auto":
                        match = next((i for i, (h, _) in enumerate(data) if not claimed(h)), None)
                    if match is not None:
                        self.window_box.current(match)
                    elif len(names) == 1 and not host_mode_mismatch(mode, host_kind_from_label(data[0][1])) and not (proj and host_kind_from_label(data[0][1]) == "chatgpt"):
                        self.window_box.current(0)
                    elif not names and mode != "chatgpt" and self.worker._headless_ready():
                        ws_label = os.path.basename(self.worker._workspace_dir() or "") or proj or "cline-cli"
                        self.window_box.set(f"Headless CLI ({ws_label})")
                    else:
                        self.window_box.set("")
                    if self._autostart_pending and self.worker.state == self.worker.IDLE:
                        if 0 <= self.window_box.current() < len(self.windows):
                            self._autostart_pending = False
                            self.after(250, self._start_selected)
                        elif self.worker._headless_ready():
                            self._autostart_pending = False
                            self._save_options()
                            self._cline_expected_active = True
                            self._cline_user_stopped = False
                            self._cline_last_hwnd = None
                            self._cline_repair_at = 0.0
                            self.worker.command("select_window", None)
                            self.worker.command("start")
                            if self.night_mode_var.get():
                                self._write_night_heartbeat(user_stopped=False)
                        else:
                            now_w = time.monotonic()
                            if now_w - getattr(self, "_last_autostart_wait_log", 0.0) >= 60.0:
                                self._last_autostart_wait_log = now_w
                                self.worker.log("Autostart waiting for Cline/VS Code host window...", "warn")
                            self.after(5000, self.refresh_windows)
                elif kind == "ram_sample":
                    if isinstance(data, tuple) and len(data) == 2:
                        self.worker.update_ram(data[0], data[1])
                elif kind == "status":
                    act = data.get("action") or "observe"
                    if act in ("goal_done", "limit_stopped"):
                        self._cline_expected_active = False
                    if act == "stopped" and self._cline_last_action == "limit_stopped":
                        continue
                    self._cline_last_action = act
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

        now_m = time.monotonic()
        if self.dots_panel is not None:
            if now_m - self._last_dots_scan_at >= 15.0:
                self._last_dots_scan_at = now_m
                try:
                    self.dots_panel.refresh_windows()
                except Exception:
                    pass
            try:
                self.dots_panel.poll(night_mode=bool(self.night_mode_var.get()))
            except Exception:
                pass

        if self.night_mode_var.get():
            if not self._user_closing and (now_m - self._last_night_hb_at >= 3.0):
                self._last_night_hb_at = now_m
                self._write_night_heartbeat(user_stopped=False)
                self._ensure_night_guardian()
            if (
                self._cline_expected_active
                and not self._cline_user_stopped
                and self.worker.state == self.worker.IDLE
                and self._cline_last_action not in ("goal_done", "send_uncertain")
            ):
                if self._cline_repair_at <= 0.0:
                    self._cline_repair_at = now_m + 8.0
                    self._append_log("[NIGHT-REPAIR] Cline worker stopped unexpectedly; restarting in 8s.", "warn")
                elif now_m >= self._cline_repair_at:
                    self._cline_repair_at = 0.0
                    if self._cline_last_hwnd:
                        self.worker.command("select_window", self._cline_last_hwnd)
                    self.worker.command("start")
                    self._append_log("[NIGHT-REPAIR] Restarted Cline worker cleanly.")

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
            "network_wait": "Network offline — waiting to auto-retry when connected.",
            "ram_wait": "Low free RAM — waiting for memory before continuing automatically.",
            "wrong_project": "Bound project inactive — holding actions until switched back.",
            "headless_running": "Headless attached — executing jobscraper turn via cline-cli.",
            "headless_wait": "Headless attach armed — waiting cleanly before next turn.",
            "desktop_active": "Background session active in hub — waiting before headless attach.",
            "stopped": "IDLE — watcher stopped.",
            "host_lost": "Host window closed — auto-repairing...",
            "limit_stopped": "LIMIT REACHED — stopped cleanly.",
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
        self._user_closing = True
        self._cline_expected_active = False
        try:
            self._write_night_heartbeat(user_stopped=True)
        except Exception:
            pass
        if self._guardian_proc is not None:
            try:
                if self._guardian_proc.poll() is None:
                    self._guardian_proc.terminate()
            except Exception:
                pass
            self._guardian_proc = None
        if self.dots_panel is not None:
            try:
                self.dots_panel.shutdown()
            except Exception:
                pass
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
        if key in ("handover_context_pct", "max_busy_minutes") and isinstance(cfg.get(key), int) and cfg[key] >= 0:
            continue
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


def _parse_cli_args(argv):
    args = {
        "autostart": False,
        "project": None,
        "config": None,
        "hwnd": None,
        "mode": None,
        "unlimited": False,
        "tab": None,
        "night_guardian": False,
        "night_resume": False,
        "target_pid": 0,
    }
    it = iter(argv)
    for token in it:
        if token == "--autostart":
            args["autostart"] = True
        elif token == "--unlimited":
            args["unlimited"] = True
        elif token == "--night-guardian":
            args["night_guardian"] = True
        elif token == "--night-resume":
            args["night_resume"] = True
        elif token == "--tab":
            args["tab"] = next(it, None)
        elif token.startswith("--tab="):
            args["tab"] = token.split("=", 1)[1]
        elif token == "--target-pid":
            try:
                args["target_pid"] = int(next(it, "0") or 0)
            except ValueError:
                pass
        elif token.startswith("--target-pid="):
            try:
                args["target_pid"] = int(token.split("=", 1)[1] or 0)
            except ValueError:
                pass
        elif token == "--mode":
            args["mode"] = next(it, None)
        elif token.startswith("--mode="):
            args["mode"] = token.split("=", 1)[1]
        elif token == "--project":
            args["project"] = next(it, None)
        elif token.startswith("--project="):
            args["project"] = token.split("=", 1)[1]
        elif token == "--config":
            args["config"] = next(it, None)
        elif token.startswith("--config="):
            args["config"] = token.split("=", 1)[1]
        elif token == "--hwnd":
            try:
                args["hwnd"] = int(next(it, "0") or 0) or None
            except ValueError:
                pass
        elif token.startswith("--hwnd="):
            try:
                args["hwnd"] = int(token.split("=", 1)[1] or 0) or None
            except ValueError:
                pass
    return args


def _install_crash_logger():
    import traceback

    def _write_crash(prefix, exc_type, exc_val, exc_tb):
        try:
            stamp = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}"
            text = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"[{stamp}] {prefix}: {exc_type.__name__}: {exc_val}\n{text}\n")
        except Exception:
            pass

    sys.excepthook = lambda et, ev, tb: _write_crash("UNCAUGHT", et, ev, tb)
    if hasattr(threading, "excepthook"):
        threading.excepthook = lambda args: _write_crash("THREAD_ERR", args.exc_type, args.exc_value, args.exc_traceback)


def main():
    global CONFIG_PATH, LOG_PATH
    cli = _parse_cli_args(sys.argv[1:])
    if cli["config"]:
        cfg_abs = os.path.abspath(cli["config"])
        CONFIG_PATH = cfg_abs
        if os.path.normcase(cfg_abs) != os.path.normcase(os.path.join(BASE_DIR, "cline_auto_continue_config.json")):
            stem, _ = os.path.splitext(cfg_abs)
            LOG_PATH = stem + ".log"
    _install_crash_logger()
    cfg = load_config(CONFIG_PATH)
    if cli["night_guardian"]:
        import dots_and_night as dn
        mutex = dn.acquire_night_guardian_mutex()
        if not mutex:
            return
        try:
            st_file = dn.night_state_path(BASE_DIR)
            if cli["target_pid"] > 0:
                st = dn.read_night_state(st_file)
                if not st.get("pid"):
                    st["pid"] = cli["target_pid"]
                    dn.write_night_state(st_file, st)
            dn.run_night_guardian(
                os.path.abspath(__file__),
                CONFIG_PATH,
                st_file,
                pid_alive_fn=_pid_alive,
                grace_s=float(cfg.get("night_repair_grace_s", 35) or 35),
                cooldown_s=float(cfg.get("night_repair_cooldown_s", 15) or 15),
            )
        finally:
            try:
                if os.name == "nt":
                    kernel32.CloseHandle(mutex)
            except Exception:
                pass
        return
    if cli["mode"] in ("auto", "cline", "chatgpt"):
        cfg["host_mode"] = cli["mode"]
        if cli["mode"] == "chatgpt":
            cfg["chatgpt_unlimited"] = True
            cfg["freeinference_daily_reset"] = False
            cfg["headless_attach"] = False
    if cli["unlimited"]:
        cfg["unlimited_mode"] = True
        cfg["freeinference_daily_reset"] = False
    if cli["project"]:
        cfg["project_name"] = cli["project"].strip()
    if cli["autostart"]:
        cfg["_cli_autostart"] = True
    if cli["hwnd"]:
        cfg["_cli_hwnd"] = cli["hwnd"]
    if cli["tab"]:
        cfg["_cli_tab"] = cli["tab"]
    night_restore = None
    if cli["night_resume"]:
        import dots_and_night as dn
        night_restore = dn.read_night_state(dn.night_state_path(BASE_DIR))
        cfg["night_mode"] = True
        save_config(cfg, CONFIG_PATH)
        cfg["_cli_tab"] = night_restore.get("active_tab") or cfg.get("_cli_tab")
        cfg["_cli_autostart"] = bool(night_restore.get("active_cline"))
        if night_restore.get("active_cline_hwnd"):
            cfg["_cli_hwnd"] = night_restore.get("active_cline_hwnd")
    app = App(cfg)
    if night_restore and app.dots_panel is not None:
        app.after(450, lambda: app.dots_panel.restore_active_lanes(
            night_restore.get("active_dots_lanes", []),
            night_restore.get("dots_hwnds", {}),
        ))
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.after(100, app.refresh_windows)
    app.mainloop()


if __name__ == "__main__":
    main()

