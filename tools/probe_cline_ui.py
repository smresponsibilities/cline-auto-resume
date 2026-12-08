# -*- coding: utf-8 -*-
"""Window diagnostics for Cline Auto-Resume: what are the controls actually called?

The detection code matches button names ("Approve", "Retry", "Resume Task"),
the composer's placeholder, and limit-notice wording. When a Cline or VS Code
update changes any of those, this tool prints the real names, so the matcher is
a two-minute fix instead of a mystery. Conversation text longer than 200
characters is never printed.

    py tools/probe_cline_ui.py list                 # visible windows of VS Code
    py tools/probe_cline_ui.py dump code            # the Cline webview's controls
    py tools/probe_cline_ui.py dump code "retry|approve|resets"
    py tools/probe_cline_ui.py dump <hwnd>          # any window, by handle
    py tools/probe_cline_ui.py dump any "Cline"     # any window whose title matches

Everything reads through UI Automation; nothing is clicked.
"""
import ctypes
import ctypes.wintypes
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cline_auto_continue import (enum_vscode_windows, read_state,          # noqa: E402
                                 read_uia_tree, wake_accessibility,
                                 window_class_name, process_exe_name)

user32 = ctypes.windll.user32


def ascii_safe(text):
    return (text or "").encode("ascii", "replace").decode()


def all_visible_windows():
    """[(hwnd, exe, class, title, rect)] for every visible top-level window."""
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def visit(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = process_exe_name(pid.value)
        if not exe:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(buf, length + 1)
        found.append((hwnd, exe, window_class_name(hwnd), buf.value))
        return True

    user32.EnumWindows(visit, 0)
    return found


def cmd_list():
    wins = all_visible_windows()
    code = [w for w in wins if w[1] in ("code.exe", "code - insiders.exe", "cline-app.exe")]
    print("Cline host windows (VS Code / Cline desktop app): %d" % len(code))
    for hwnd, exe, cls, title in code:
        print("  hwnd=%s exe=%s class=%s title=%r" % (hwnd, exe, cls, ascii_safe(title)))
    if not code:
        print("None open. Every visible top-level window:")
        for hwnd, exe, cls, title in wins[:40]:
            print("  hwnd=%s exe=%-22s title=%r" % (hwnd, exe, ascii_safe(title)[:50]))


def resolve_target(arg):
    if arg in ("code", "cline"):
        wins = enum_vscode_windows()
        if not wins:
            raise SystemExit("no Cline host window found — open one and retry")
        return wins[0][0], wins[0][1]
    if arg.isdigit():
        for hwnd, _exe, _cls, title in all_visible_windows():
            if hwnd == int(arg):
                return hwnd, title
        raise SystemExit("no visible window with hwnd %s" % arg)
    for hwnd, _exe, _cls, title in all_visible_windows():
        if arg.casefold() in title.casefold():
            return hwnd, title
    raise SystemExit("no visible window title matches %r" % arg)


def cmd_dump(arg, pattern=None):
    regex = re.compile(pattern, re.I) if pattern else None
    import uiautomation as auto
    with auto.UIAutomationInitializerInThread():
        if arg in ("code", "cline"):
            root = title = hwnd = None
            for cand, _t, _r in enum_vscode_windows():
                try:
                    win = auto.ControlFromHandle(cand)
                    wake_accessibility(win)
                    tree = read_uia_tree(win)
                except Exception:
                    continue
                if any(n.type == "DocumentControl" and n.children for n in tree.walk()):
                    root, title, hwnd = tree, _t, cand
                    break
            if root is None:
                raise SystemExit("no readable Cline host window found")
        else:
            hwnd, title = resolve_target(arg)
            win = auto.ControlFromHandle(hwnd)
            wake_accessibility(win)
            root = read_uia_tree(win)
        print("WINDOW hwnd=%s title=%r" % (hwnd, ascii_safe(title)))
        docs = [n for n in root.walk() if n.type == "DocumentControl"]
        print("documents: %d (%s)" % (len(docs), ", ".join(
            ascii_safe(d.name)[:30] or "unnamed" for d in docs) or "none"))
        doc = None
        for candidate in docs:
            state = read_state(candidate)
            if state.prompt is not None or state.approve is not None \
                    or state.retry is not None or state.resume is not None:
                doc = candidate
                break
        scope = doc if doc is not None else root
        print("scanning: %s" % ("the Cline webview document" if doc is not None
                                else "the whole window (no webview recognised)"))
        for node in scope.walk():
            name = node.name.strip()
            if not name or len(name) > 200:
                continue
            if regex and not regex.search(name):
                continue
            left, top, right, bottom = node.rect
            print("  %-20s %-64r w=%-5d y=%d" % (node.type, ascii_safe(name)[:64],
                                                 right - left, top))
        if doc is not None:
            state = read_state(doc)
            print("detection: prompt=%s approve=%s retry=%s resume=%s busy=%s limit=%r"
                  % (state.prompt is not None, state.approve is not None,
                     state.retry is not None, state.resume is not None,
                     state.busy, state.limit_phrase))


def main(argv):
    if len(argv) < 2 or argv[1] not in ("list", "dump"):
        raise SystemExit(__doc__)
    if argv[1] == "list":
        cmd_list()
        return
    cmd_dump(argv[2] if len(argv) > 2 else "code",
             argv[3] if len(argv) > 3 else None)


if __name__ == "__main__":
    main(sys.argv)
