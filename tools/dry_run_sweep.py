# -*- coding: utf-8 -*-
r"""Dry-run sweep: visit the chats in the Cline desktop app's sidebar and report,
for each one, exactly what Auto-Resume would do there — without typing or
clicking anything inside a chat. Only sidebar navigation is clicked.

    py tools\dry_run_sweep.py            # visit up to 5 chats
    py tools\dry_run_sweep.py --max 8
    py tools\dry_run_sweep.py --return-to "my chat title"

With dry_run enabled in the config the same report is produced by the watcher
itself for the chat that is open; this script extends it across many chats.
"""
import os
import queue
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cline_auto_continue as m                                            # noqa: E402
import uiautomation as auto                                                # noqa: E402

ACTION_NAMES = {"new", "schedule", "customize", "projects", "schedules",
                "cline home", "search sessions", "previous page", "next page",
                "stop agent", "attach files"}
EXCLUDE_PREFIX = ("delete", "go to", "scheduled", "search", "sort", "filter",
                  "provider:", "model:", "workspace ", "more options")


def ascii_safe(text):
    """Console-safe form of a UI name (cp1252 terminals choke on arrows etc.)."""
    return (text or "").encode("ascii", "replace").decode()


def is_session_row(n):
    name = n.name.strip()
    if n.type != "ButtonControl" or not n.visible:
        return False
    if n.rect[2] - n.rect[0] < 440:               # session rows span the sidebar
        return False
    low = name.casefold()
    if low in ACTION_NAMES or low.startswith(EXCLUDE_PREFIX):
        return False
    return True


def click_until_done(ui, node, what, tries=3):
    for attempt in range(tries):
        try:
            ui.click(node)
            return True
        except RuntimeError as exc:
            print("    click %d/%d failed: %s" % (attempt + 1, tries, exc))
            time.sleep(8)
    print("    giving up on %s" % what)
    return False


def go_home(ui, doc):
    home = next((n for n in doc.walk() if n.type == "ButtonControl"
                 and n.name.strip().casefold() == "cline home"), None)
    if home is not None:
        click_until_done(ui, home, "Cline home")
    else:
        back = next((n for n in doc.walk() if n.type == "ButtonControl"
                     and n.name.strip().casefold() == "previous page"), None)
        if back is not None:
            click_until_done(ui, back, "Previous page")
        else:
            print("    no way back found; staying put")
    time.sleep(2.5)


def read_chat(ui):
    root = ui.snapshot()
    doc = ui.webview_root(root)
    return doc, m.read_state(doc)


with auto.UIAutomationInitializerInThread():
    cfg = dict(m.DEFAULT_CONFIG)
    cfg["dry_run"] = True
    worker = m.MonitorWorker(queue.Queue(), cfg)
    worker.state = worker.MONITORING
    ui = worker.ui

    doc, state = read_chat(ui)
    print("home hwnd=%s prompt=%s" % (worker.hwnd, state.prompt is not None))
    if state.prompt is not None:                  # a chat is open — back out first
        go_home(ui, doc)
        doc, state = read_chat(ui)

    rows = [n for n in doc.walk() if is_session_row(n)]
    names, seen = [], set()
    for n in rows:
        name = n.name.strip()
        if name not in seen:
            seen.add(name)
            names.append(name)
    names = names[:int(sys.argv[sys.argv.index("--max") + 1]) if "--max" in sys.argv else 5]
    print("chats to visit: %d\n" % len(names))

    report = []
    for index, name in enumerate(names, 1):
        doc, _ = read_chat(ui)
        row = next((n for n in doc.walk() if is_session_row(n)
                    and n.name.strip().startswith(name[:40])), None)
        if row is None:
            print("%d. %r — row vanished from the sidebar" % (index, ascii_safe(name)[:60]))
            continue
        if not click_until_done(ui, row, "chat %d" % index):
            continue
        time.sleep(3)
        try:
            doc, state = read_chat(ui)
        except Exception as exc:
            print("%d. %r — could not read: %s" % (index, ascii_safe(name)[:60], exc))
            go_home(ui, doc)
            continue
        action, target = m.decide_action(state, cfg)
        would = {
            "resume": 'would click "Resume Task"',
            "approve": 'would click "Approve"',
            "retry": 'would click "Retry"',
            "wait_limit": "would wait out the limit" + (
                " (reset %s)" % state.limit_reset.strftime("%H:%M")
                if state.limit_reset else " (no reset time; wait for notice to clear)"),
            "send": "would send the continue message as you",
            "observe": "would do nothing (running, or nothing to act on)",
        }[action]
        if not any((state.prompt, state.approve, state.retry,
                    state.resume, state.busy, state.limit_phrase)):
            would = "no composer here (not a chat view — sidebar entry, project or schedule)"
        print("%d. %s" % (index, ascii_safe(name)[:70]))
        print("   prompt=%s approve=%s retry=%s resume=%s busy=%s limit=%r"
              % (state.prompt is not None, state.approve is not None,
                 state.retry is not None, state.resume is not None,
                 state.busy, state.limit_phrase))
        print("   -> %s\n" % would)
        report.append((name, action))
        go_home(ui, doc)

    return_row = None
    if "--return-to" in sys.argv:
        return_row = sys.argv[sys.argv.index("--return-to") + 1]
    if return_row:
        print("returning to the chat that started with %r…" % return_row[:40])
        doc, _ = read_chat(ui)
        row = next((n for n in doc.walk() if is_session_row(n)
                    and n.name.strip().startswith(return_row)), None)
        if row is not None:
            click_until_done(ui, row, "return chat")
            time.sleep(2)

    print("\nSweep complete: %d chat(s) visited, nothing typed, nothing sent."
          % len(report))

