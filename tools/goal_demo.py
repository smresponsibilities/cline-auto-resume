# -*- coding: utf-8 -*-
"""Demo: goal mode with dry_run — shows the exact message the watcher would
send into the open chat, and the goal-done stop, without touching anything."""
import os
import queue
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cline_auto_continue as m                                            # noqa: E402
import uiautomation as auto                                                # noqa: E402


def safe(text):
    return str(text).encode("ascii", "replace").decode()


def node(name="", kind="GroupControl", parent=None):
    n = m.Node(name, kind, (0, 0, 10, 10))
    if parent is not None:
        n.parent = parent
        parent.children.append(n)
    return n


with auto.UIAutomationInitializerInThread():
    worker = m.MonitorWorker(queue.Queue(), dict(m.DEFAULT_CONFIG))
    worker.state = worker.MONITORING
    worker.cfg["dry_run"] = True
    worker.cfg["goal"] = "Count to 5 in this chat, then finish"
    worker.cfg["message"] = "Continue from where you left off."

    print("--- 1. one watcher tick against the open chat (dry run) ---")
    worker._scan()
    while not worker.out.empty():
        kind, data = worker.out.get_nowait()
        if kind == "log":
            print("  LOG:", safe(data[0]))
        elif kind == "status":
            print("  STATUS:", safe(data))

    print("\n--- 2. goal message it would send on the next idle ---")
    worker._send_message()
    while not worker.out.empty():
        kind, data = worker.out.get_nowait()
        if kind == "log":
            print("  LOG:", safe(data[0]))

    print("\n--- 3. the moment the agent ends a message with the marker ---")
    doc = node("Cline", "DocumentControl")
    feed = node("chat messages", doc)
    node("Counted to 5. GOAL REACHED — applied everything asked.", feed)
    state = m.read_state(doc, worker.cfg["goal_done_marker"])
    decision = m.goal_decision(worker.cfg["goal"], state.goal_done, 4, 30)
    print("  goal_done=%s decision=%s -> watcher stops, chat left alone"
          % (state.goal_done, decision))
