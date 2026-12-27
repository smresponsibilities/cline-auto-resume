# -*- coding: utf-8 -*-
"""Two-tab Single-Dot (20 min, max 3 helpers) & Night Mode self-repair module for Cline Auto-Resume."""

import ctypes
import json
import os
import queue
import subprocess
import sys
import time
import tkinter as tk
from tkinter import scrolledtext, ttk

MAX_DOTS_LANES = 1
DOTS_DEFAULT_IDLE_S = 1200
DOTS_DEFAULT_SCAN_S = 30
NIGHT_GUARDIAN_MUTEX = "ClineAutoResume:NightGuardian"

DEFAULT_DOTS_SLOT_FILES = ("chatgpt_dots_config.json",)
DEFAULT_SLOT_TITLES = ("ChatGPT / OpenAI Dot (1 Dot · 20m · Max 3 Helpers)",)


def clamp_dots_slot_paths(base_dir, configured_paths=None, max_lanes=MAX_DOTS_LANES):
    """Return at most MAX_DOTS_LANES (1) resolved Dot config path."""
    cap = max(1, min(MAX_DOTS_LANES, int(max_lanes or MAX_DOTS_LANES)))
    raw = list(configured_paths) if configured_paths else list(DEFAULT_DOTS_SLOT_FILES)
    out = []
    for item in raw[:cap]:
        p = str(item or "").strip()
        if not p:
            continue
        out.append(p if os.path.isabs(p) else os.path.join(base_dir, p))
    while len(out) < cap:
        idx = len(out)
        fallback = DEFAULT_DOTS_SLOT_FILES[idx] if idx < len(DEFAULT_DOTS_SLOT_FILES) else "chatgpt_dots_config.json"
        out.append(os.path.join(base_dir, fallback))
    return out[:cap]


def night_state_path(base_dir):
    return os.path.join(base_dir, "night_mode_state.json")


def default_night_state():
    return {
        "night_mode": False,
        "user_stopped": False,
        "pid": 0,
        "config_path": "",
        "active_tab": "cline",
        "active_cline": False,
        "active_cline_hwnd": None,
        "active_dots_lanes": [],
        "dots_hwnds": {},
        "heartbeat_at": 0.0,
        "restarts": 0,
        "last_restart_at": 0.0,
    }


def read_night_state(path):
    state = default_night_state()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            state.update(raw)
    except (OSError, ValueError, TypeError):
        pass
    return state


def write_night_state(path, state):
    merged = default_night_state()
    if isinstance(state, dict):
        merged.update(state)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, indent=2)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def acquire_night_guardian_mutex():
    """Acquire process-wide Windows mutex for Night Mode Guardian; return handle or None."""
    if os.name != "nt":
        return object()
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, NIGHT_GUARDIAN_MUTEX)
    if not handle:
        return None
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def _kill_pid_tree(pid):
    try:
        pid = int(pid or 0)
    except Exception:
        return
    if pid <= 0 or pid == os.getpid():
        return
    if os.name == "nt":
        try:
            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=5, capture_output=True, creationflags=no_win)
        except Exception:
            pass
    else:
        try:
            os.kill(pid, 15)
        except Exception:
            pass


def _preferred_pythonw():
    exe = sys.executable
    if os.name == "nt" and exe.lower().endswith("python.exe"):
        cand = exe[:-10] + "pythonw.exe"
        if os.path.isfile(cand):
            return cand
    return exe


def evaluate_guardian_step(
    state,
    *,
    now=None,
    is_pid_alive=None,
    grace_s=35.0,
    cooldown_s=15.0,
):
    """Pure decision helper for Night Mode Guardian: returns ('exit'|'wait'|'restart', reason)."""
    if not isinstance(state, dict) or not state.get("night_mode") or state.get("user_stopped"):
        return "exit", "night_mode_disabled_or_user_stopped"

    now = time.time() if now is None else float(now)
    pid = int(state.get("pid") or 0)
    hb = float(state.get("heartbeat_at") or 0.0)
    last_restart = float(state.get("last_restart_at") or 0.0)
    alive = bool(is_pid_alive(pid)) if (is_pid_alive and pid > 0) else False

    if alive and (hb <= 0.0 or (now - hb) <= float(grace_s)):
        return "wait", "healthy"

    restarts = int(state.get("restarts") or 0)
    eff_cooldown = float(cooldown_s) if restarts < 6 else max(float(cooldown_s), 60.0)
    if last_restart > 0.0 and (now - last_restart) < eff_cooldown:
        return "wait", "restart_cooldown"

    reason = "process_dead" if not alive else f"heartbeat_stale_{int(now - hb)}s"
    return "restart", reason


def spawn_night_guardian(script_path, config_path, base_dir, target_pid=None):
    """Spawn hidden out-of-process Night Guardian if not already running."""
    cmd = [
        _preferred_pythonw(),
        script_path,
        "--night-guardian",
        "--config",
        config_path,
        "--target-pid",
        str(int(target_pid or os.getpid())),
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    return subprocess.Popen(cmd, cwd=base_dir, close_fds=True, creationflags=flags)


def run_night_guardian(
    script_path,
    config_path,
    state_file,
    *,
    pid_alive_fn,
    kill_pid_fn=_kill_pid_tree,
    spawn_fn=None,
    poll_s=5.0,
    grace_s=35.0,
    cooldown_s=15.0,
    max_ticks=None,
):
    """Self-repair supervisor loop: restarts GUI/workers with --night-resume on crash or hang."""
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        ticks += 1
        state = read_night_state(state_file)
        action, reason = evaluate_guardian_step(
            state,
            now=time.time(),
            is_pid_alive=pid_alive_fn,
            grace_s=grace_s,
            cooldown_s=cooldown_s,
        )
        if action == "exit":
            return reason
        if action == "restart":
            old_pid = int(state.get("pid") or 0)
            if old_pid > 0 and pid_alive_fn(old_pid):
                kill_pid_fn(old_pid)
            state["restarts"] = int(state.get("restarts") or 0) + 1
            state["last_restart_at"] = time.time()
            state["heartbeat_at"] = time.time()
            state["pid"] = 0
            write_night_state(state_file, state)
            cfg = state.get("config_path") or config_path
            cmd = [_preferred_pythonw(), script_path, "--config", cfg, "--night-resume"]
            if spawn_fn is not None:
                spawn_fn(cmd, reason)
            else:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
                subprocess.Popen(cmd, cwd=os.path.dirname(os.path.abspath(script_path)), close_fds=True, creationflags=flags)
        time.sleep(poll_s)
    return "max_ticks"


def assign_distinct_chatgpt_windows(windows, mod, max_lanes=MAX_DOTS_LANES):
    """Filter strictly to ChatGPT/Dots hosts and select up to MAX_DOTS_LANES (1) unclaimed window."""
    chat_wins = mod.filter_windows_for_mode(windows, "chatgpt")
    cap = max(1, min(MAX_DOTS_LANES, int(max_lanes or MAX_DOTS_LANES)))
    free = [(h, t) for h, t, _ in chat_wins if not mod.claimed(h)]
    if not free:
        free = [(h, t) for h, t, _ in chat_wins]
    assigned = []
    used = set()
    for h, t in free:
        if h in used:
            continue
        used.add(h)
        assigned.append((h, t))
        if len(assigned) >= cap:
            break
    return assigned


def _normalize_dots_slot_cfg(slot_cfg, default_cfg, slot_idx):
    cfg = dict(default_cfg)
    if isinstance(slot_cfg, dict):
        for k, v in slot_cfg.items():
            if k in cfg:
                cfg[k] = v
    cfg["host_mode"] = "chatgpt"
    cfg["chatgpt_unlimited"] = True
    cfg["unlimited_mode"] = True
    cfg["watch_browser_chatgpt"] = True
    cfg["headless_attach"] = False
    cfg["freeinference_daily_reset"] = False
    cfg["pause_on_low_ram"] = False
    cfg["auto_approve"] = True
    cfg["auto_resume"] = True
    cfg["auto_retry"] = True
    cfg["auto_continue"] = True
    cfg["restore_minimized_when_idle"] = True
    cfg["idle_quiet_s"] = int(cfg.get("idle_quiet_s") or DOTS_DEFAULT_IDLE_S)
    if cfg["idle_quiet_s"] <= 0:
        cfg["idle_quiet_s"] = DOTS_DEFAULT_IDLE_S
    if int(cfg.get("scan_interval_s") or 0) <= 0:
        cfg["scan_interval_s"] = DOTS_DEFAULT_SCAN_S
    cfg["chatgpt_dots_max_lanes"] = MAX_DOTS_LANES
    slot_title = DEFAULT_SLOT_TITLES[slot_idx] if slot_idx < len(DEFAULT_SLOT_TITLES) else "ChatGPT / OpenAI Dot"
    return cfg, slot_title


class DotsLane:
    """Single ChatGPT / OpenAI Dot worker lane."""

    def __init__(self, slot_idx, config_path, mod):
        self.slot_idx = int(slot_idx)
        self.slot_id = self.slot_idx + 1
        self.config_path = config_path
        self.mod = mod
        raw = {}
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            raw = {}
        self._extra_meta = {k: v for k, v in raw.items() if k not in mod.DEFAULT_CONFIG}
        self.cfg, self.title = _normalize_dots_slot_cfg(raw, mod.DEFAULT_CONFIG, self.slot_idx)
        self.worker = mod.MonitorWorker(queue.Queue(), self.cfg)
        self.worker.start()
        self.selected_hwnd = None
        self.user_stopped = True
        self.expected_active = False
        self.last_action = "stopped"
        self.repair_scheduled_at = 0.0

    def save(self):
        payload = {key: self.cfg.get(key) for key in self.mod.DEFAULT_CONFIG}
        payload.update(self._extra_meta)
        try:
            tmp = f"{self.config_path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp, self.config_path)
            self._last_file_mtime = self._read_mtime()
            return True
        except OSError:
            return False

    def start_watching(self, hwnd):
        if not hwnd:
            return False
        if self.worker.state != self.worker.IDLE:
            return True
        self.selected_hwnd = hwnd
        self.user_stopped = False
        self.expected_active = True
        self.repair_scheduled_at = 0.0
        self.save()
        self.worker.command("config", dict(self.cfg))
        self.worker.command("select_window", hwnd)
        self.worker.command("start")
        return True

    def stop_watching(self):
        self.user_stopped = True
        self.expected_active = False
        self.repair_scheduled_at = 0.0
        self._last_file_mtime = self._read_mtime()

    def _read_mtime(self):
        try:
            return os.stat(self.config_path).st_mtime
        except OSError:
            return 0.0

    def reload_if_changed(self):
        mtime = self._read_mtime()
        if mtime <= 0.0 or mtime == getattr(self, "_last_file_mtime", 0.0):
            return False
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return False
        self._last_file_mtime = mtime
        if not isinstance(raw, dict):
            return False
        self._extra_meta = {k: v for k, v in raw.items() if k not in self.mod.DEFAULT_CONFIG}
        new_cfg, _ = _normalize_dots_slot_cfg(raw, self.mod.DEFAULT_CONFIG, self.slot_idx)
        changed = any(
            new_cfg.get(k) != self.cfg.get(k)
            for k in ("idle_quiet_s", "goal", "message", "scan_interval_s", "goal_max_sends", "stop_on_limit")
        )
        self.cfg.update(new_cfg)
        if changed:
            self.worker.command("config", dict(self.cfg))
        return changed
        if self.worker.state != self.worker.IDLE:
            self.worker.command("stop")

    def shutdown(self):
        self.stop_watching()
        self.worker.shutdown()
        self.worker.join(timeout=2)


class DotsPanel:
    """Tk UI controller for the Dots tab: manages our single ChatGPT / OpenAI Dot @ 20 min wait."""

    def __init__(self, parent, app, mod):
        self.parent = parent
        self.app = app
        self.mod = mod
        self.lanes = []
        self.chat_windows = []
        self.lane_widgets = []
        paths = clamp_dots_slot_paths(mod.BASE_DIR, app.cfg.get("dots_slot_configs"), MAX_DOTS_LANES)
        for idx, p in enumerate(paths):
            self.lanes.append(DotsLane(idx, p, mod))
        self.master_status_var = tk.StringVar(
            value=f"Single Dot controller · Default wait {DOTS_DEFAULT_IDLE_S}s (20 min) · Max 3 helpers/wave · Non-Jobscraper"
        )
        self._build()

    def _build(self):
        dark_bg = self.mod.DARK_BG
        dark_fg = self.mod.DARK_FG
        accent = self.mod.ACCENT

        lane = self.lanes[0]
        top = tk.Frame(self.parent, bg=dark_bg)
        top.pack(fill="x", padx=10, pady=(8, 4))
        tk.Label(top, textvariable=self.master_status_var, bg=dark_bg, fg=accent,
                 wraplength=540, justify="left").pack(anchor="w")

        win_row = tk.Frame(self.parent, bg=dark_bg)
        win_row.pack(fill="x", padx=10, pady=4)
        tk.Label(win_row, text="Dot window:", bg=dark_bg, fg=dark_fg).pack(side="left")
        win_var = tk.StringVar()
        win_box = ttk.Combobox(win_row, textvariable=win_var, width=36, state="readonly")
        win_box.pack(side="left", padx=6, fill="x", expand=True)
        tk.Button(win_row, text="Refresh", bg="#2b2d31", fg=dark_fg,
                  command=self.refresh_windows).pack(side="left")

        timing_row = tk.Frame(self.parent, bg=dark_bg)
        timing_row.pack(fill="x", padx=10, pady=4)
        tk.Label(timing_row, text="Idle wait (s):", bg=dark_bg, fg=dark_fg).pack(side="left")
        idle_var = tk.StringVar(value=str(lane.cfg.get("idle_quiet_s", DOTS_DEFAULT_IDLE_S)))
        tk.Entry(timing_row, textvariable=idle_var, width=8, bg="#2b2d31", fg=dark_fg,
                 insertbackground=dark_fg).pack(side="left", padx=(4, 8))
        tk.Button(timing_row, text="Set 20m (1200s)", bg="#2b2d31", fg=dark_fg,
                  command=lambda: self.set_all_idle(DOTS_DEFAULT_IDLE_S)).pack(side="left", padx=(0, 8))
        tk.Button(timing_row, text="Auto-Select Dot", bg="#1d4d6b", fg="white",
                  command=self.auto_assign_windows).pack(side="left")

        status_var = tk.StringVar(value="IDLE — select your ChatGPT / Dot window and click Start Dot")
        tk.Label(self.parent, textvariable=status_var, bg=dark_bg, fg=accent,
                 wraplength=540, justify="left").pack(anchor="w", padx=10, pady=4)

        btn_row = tk.Frame(self.parent, bg=dark_bg)
        btn_row.pack(fill="x", padx=10, pady=4)
        tk.Button(btn_row, text="Start Dot", width=11, bg="#235543", fg="white",
                  command=lambda: self.start_lane(lane, win_box, idle_var)).pack(side="left", padx=(0, 6))
        tk.Button(btn_row, text="Stop Dot", width=11, bg="#5a2323", fg="white",
                  command=lane.stop_watching).pack(side="left", padx=(0, 6))
        tk.Button(btn_row, text="Send now…", width=12, bg="#2b2d31", fg=dark_fg,
                  command=lambda: lane.worker.command("send_now")).pack(side="left", padx=(0, 6))
        tk.Button(btn_row, text="Save Dot Config", width=14, bg="#1d4d6b", fg="white",
                  command=lambda: self._save_ui(lane, idle_var)).pack(side="left")

        app_row = tk.Frame(self.parent, bg=dark_bg)
        app_row.pack(fill="x", padx=10, pady=(0, 4))
        tk.Button(app_row, text="Open ChatGPT/Dot", bg="#1d4d6b", fg="white",
                  command=lambda: getattr(self.app, "_open_chatgpt_clicked", self.mod.launch_chatgpt_or_dots_app)()).pack(side="left", fill="x", expand=True, padx=(0, 4))
        tk.Button(app_row, text="Close Apps", bg="#5a2323", fg="white",
                  command=lambda: getattr(self.app, "_close_apps_clicked", lambda: self.mod.close_automation_apps())()).pack(side="left", fill="x", expand=True)

        tk.Label(self.parent, text="Dot Goal (sent on first turn):", bg=dark_bg, fg=dark_fg).pack(anchor="w", padx=10, pady=(6, 2))
        self.dot_goal_var = tk.StringVar(value=lane.cfg.get("goal", ""))
        tk.Entry(self.parent, textvariable=self.dot_goal_var, bg="#2b2d31", fg=dark_fg,
                 insertbackground=dark_fg).pack(fill="x", padx=10)

        tk.Label(self.parent, text="Dot Continue Prompt (Clickless Semantic, Separately, OmniScrobbler, SEO/Dist):", bg=dark_bg, fg=dark_fg).pack(anchor="w", padx=10, pady=(6, 2))
        self.dot_msg_box = scrolledtext.ScrolledText(
            self.parent, height=13, bg="#2b2d31", fg=dark_fg, insertbackground=dark_fg, wrap="word"
        )
        self.dot_msg_box.insert("1.0", lane.cfg.get("message", ""))
        self.dot_msg_box.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        self._syncing_ui = False
        self._autosave_after_id = None
        def _schedule_ui_save(*_a):
            if self._syncing_ui:
                return
            if self._autosave_after_id is not None:
                try:
                    self.app.after_cancel(self._autosave_after_id)
                except Exception:
                    pass
            self._autosave_after_id = self.app.after(600, lambda: self._save_ui(lane, idle_var, silent=True))
        idle_var.trace_add("write", _schedule_ui_save)
        self.dot_goal_var.trace_add("write", _schedule_ui_save)
        self.dot_msg_box.bind("<KeyRelease>", _schedule_ui_save)

        self.lane_widgets.append({
            "lane": lane,
            "win_var": win_var,
            "win_box": win_box,
            "idle_var": idle_var,
            "status_var": status_var,
        })

    def _save_ui(self, lane, idle_var, silent=False):
        self._autosave_after_id = None
        try:
            idle_s = max(60, min(7200, int(str(idle_var.get() or DOTS_DEFAULT_IDLE_S).strip())))
        except ValueError:
            if silent:
                return
            idle_s = DOTS_DEFAULT_IDLE_S
        if not silent:
            idle_var.set(str(idle_s))
        lane.cfg["idle_quiet_s"] = idle_s
        lane.cfg["goal"] = self.dot_goal_var.get().strip()
        msg = self.dot_msg_box.get("1.0", "end").strip()
        if msg:
            lane.cfg["message"] = msg
        lane.save()
        lane.worker.command("config", dict(lane.cfg))
        if not silent:
            self.master_status_var.set(f"Saved Dot config (idle {idle_s}s / {idle_s // 60} min).")

    def set_all_idle(self, seconds=DOTS_DEFAULT_IDLE_S):
        sec = max(60, min(7200, int(seconds)))
        for item in self.lane_widgets:
            lane = item["lane"]
            lane.cfg["idle_quiet_s"] = sec
            item["idle_var"].set(str(sec))
            lane.save()
            lane.worker.command("config", dict(lane.cfg))
        self.master_status_var.set(f"Dot wait set to {sec}s ({sec // 60} min).")

    def refresh_windows(self):
        wins = self.mod.enum_vscode_windows(include_browser_chatgpt=True)
        self.update_windows(wins)

    def update_windows(self, raw_windows):
        self.chat_windows = self.mod.filter_windows_for_mode(raw_windows, "chatgpt")
        names = [f"{t[:48]} [hwnd {h}]" for h, t, _ in self.chat_windows]
        hwnds = [h for h, _, _ in self.chat_windows]
        for item in self.lane_widgets:
            wb = item["win_box"]
            lane = item["lane"]
            cur = lane.selected_hwnd
            wb["values"] = names
            if cur in hwnds:
                wb.current(hwnds.index(cur))
            elif len(names) == 1 and wb.current() < 0:
                wb.current(0)
                lane.selected_hwnd = hwnds[0]
            elif wb.current() < 0 or wb.current() >= len(names):
                wb.set("")
        if names:
            self.master_status_var.set(f"Detected {len(names)} ChatGPT/Dot window(s) · 1 Dot active max · 20m wait.")

    def auto_assign_windows(self):
        self.refresh_windows()
        assigned = assign_distinct_chatgpt_windows(self.chat_windows, self.mod, MAX_DOTS_LANES)
        hwnds = [h for h, _, _ in self.chat_windows]
        for idx, item in enumerate(self.lane_widgets):
            lane = item["lane"]
            if idx < len(assigned):
                h, _ = assigned[idx]
                lane.selected_hwnd = h
                if h in hwnds:
                    item["win_box"].current(hwnds.index(h))
            else:
                lane.selected_hwnd = None
                item["win_box"].set("")
        return len(assigned)

    def start_lane(self, lane, win_box, idle_var, hwnd_override=None):
        self._save_ui(lane, idle_var)
        hwnd = hwnd_override
        if hwnd is None:
            idx = win_box.current()
            if 0 <= idx < len(self.chat_windows):
                hwnd = self.chat_windows[idx][0]
        if not hwnd:
            self.app._append_log(f"[Dot] Open/select your ChatGPT/Dot window first.", "warn")
            return False
        return lane.start_watching(hwnd)

    def start_all(self):
        if not self.chat_windows:
            self.auto_assign_windows()
        item = self.lane_widgets[0]
        return 1 if self.start_lane(item["lane"], item["win_box"], item["idle_var"]) else 0

    def stop_all(self):
        for item in self.lane_widgets:
            item["lane"].stop_watching()
            item["status_var"].set("IDLE — stopped")

    def poll(self, night_mode=False):
        now = time.monotonic()
        for item in self.lane_widgets:
            lane = item["lane"]
            if hasattr(lane, "reload_if_changed") and lane.reload_if_changed():
                self._syncing_ui = True
                try:
                    if "idle_var" in item:
                        item["idle_var"].set(str(lane.cfg.get("idle_quiet_s", DOTS_DEFAULT_IDLE_S)))
                    if hasattr(self, "dot_goal_var"):
                        self.dot_goal_var.set(lane.cfg.get("goal", ""))
                    if hasattr(self, "dot_msg_box"):
                        cur = self.dot_msg_box.get("1.0", "end").strip()
                        nxt = str(lane.cfg.get("message", "") or "").strip()
                        if nxt and nxt != cur:
                            self.dot_msg_box.delete("1.0", "end")
                            self.dot_msg_box.insert("1.0", nxt)
                except Exception:
                    pass
                finally:
                    self._syncing_ui = False
            while True:
                try:
                    kind, data = lane.worker.out.get_nowait()
                except queue.Empty:
                    break
                if kind == "log":
                    line, _lvl = data
                    self.app._append_log(f"[Dot] {line}")
                elif kind == "status":
                    action = data.get("action", "observe")
                    if action == "stopped" and lane.last_action in ("limit_stopped", "host_lost"):
                        continue
                    lane.last_action = action
                    lim = f" ({data['limit'][:45]})" if data.get("limit") else ""
                    item["status_var"].set(f"{action.upper()}{lim}")
                    if action in ("goal_done", "limit_stopped"):
                        lane.expected_active = False
            if night_mode and lane.expected_active and not lane.user_stopped and lane.worker.state == lane.worker.IDLE:
                if lane.last_action not in ("goal_done", "send_uncertain", "limit_stopped"):
                    if lane.repair_scheduled_at <= 0.0:
                        delay_s = 4.0 if lane.last_action == "host_lost" else 8.0
                        lane.repair_scheduled_at = now + delay_s
                        msg = f"[NIGHT-REPAIR] Dot watcher stopped unexpectedly ({lane.last_action}); restarting in {int(delay_s)}s."
                        item["status_var"].set(f"NIGHT-REPAIR — restarting in {int(delay_s)}s...")
                        self.app._append_log(msg, "warn")
                        try:
                            lane.worker.log(msg, "warn")
                        except Exception:
                            pass
                    elif now >= lane.repair_scheduled_at:
                        lane.repair_scheduled_at = 0.0
                        if lane.last_action == "host_lost":
                            self.refresh_windows()
                            hwnd_set = {h for h, _, _ in self.chat_windows}
                            target_h = lane.selected_hwnd if lane.selected_hwnd in hwnd_set else None
                            if target_h is None and self.chat_windows:
                                assigned = assign_distinct_chatgpt_windows(self.chat_windows, self.mod, MAX_DOTS_LANES)
                                if assigned:
                                    target_h = assigned[0][0]
                            if target_h is None:
                                last_launch = getattr(lane, "_launch_attempted_at", 0.0)
                                if now - last_launch >= 25.0:
                                    lane._launch_attempted_at = now
                                    ok_l, l_msg = self.mod.launch_chatgpt_or_dots_app()
                                    msg = f"[NIGHT-REPAIR] ChatGPT/Dot window closed; relaunch attempt ({ok_l}: {l_msg}), retrying in 5s."
                                    self.app._append_log(msg, "warn")
                                    try:
                                        lane.worker.log(msg, "warn")
                                    except Exception:
                                        pass
                                lane.repair_scheduled_at = now + 5.0
                                item["status_var"].set("NIGHT-REPAIR — waiting for ChatGPT/Dot window...")
                            else:
                                lane._launch_attempted_at = 0.0
                                lane.selected_hwnd = target_h
                                lane.last_action = "restarting"
                                lane.start_watching(target_h)
                                msg = f"[NIGHT-REPAIR] Reattached Dot watcher (hwnd={target_h})."
                                self.app._append_log(msg)
                                try:
                                    lane.worker.log(msg)
                                except Exception:
                                    pass
                        elif lane.selected_hwnd:
                            lane.start_watching(lane.selected_hwnd)
                            msg = f"[NIGHT-REPAIR] Restarted Dot watcher (hwnd={lane.selected_hwnd})."
                            self.app._append_log(msg)
                            try:
                                lane.worker.log(msg)
                            except Exception:
                                pass

    def active_lane_ids(self):
        return [ln.slot_id for ln in self.lanes if ln.expected_active or ln.worker.state != ln.worker.IDLE]

    def lane_hwnd_map(self):
        return {str(ln.slot_id): ln.selected_hwnd for ln in self.lanes if ln.selected_hwnd}

    def restore_active_lanes(self, lane_ids, hwnd_map=None):
        self.refresh_windows()
        want = set(int(x) for x in (lane_ids or []) if 1 <= int(x) <= MAX_DOTS_LANES)
        if not want:
            return 0
        assigned = assign_distinct_chatgpt_windows(self.chat_windows, self.mod, MAX_DOTS_LANES)
        avail = [h for h, _ in assigned]
        hwnd_set = {h for h, _, _ in self.chat_windows}
        item = self.lane_widgets[0]
        lane = item["lane"]
        saved_h = (hwnd_map or {}).get(str(lane.slot_id))
        h = saved_h if (saved_h in hwnd_set) else (avail[0] if avail else None)
        if h:
            return 1 if self.start_lane(lane, item["win_box"], item["idle_var"], hwnd_override=h) else 0
        self.mod.launch_chatgpt_or_dots_app()
        lane.expected_active = True
        lane.user_stopped = False
        lane.last_action = "host_lost"
        lane._launch_attempted_at = time.monotonic()
        lane.repair_scheduled_at = time.monotonic() + 12.0
        item["status_var"].set("NIGHT-REPAIR — waiting for ChatGPT/Dot window...")
        return 1

    def shutdown(self):
        for lane in self.lanes:
            lane.shutdown()
