# Cline Auto-Resume for Windows

**Don't let a finished API call, a rate limit, a permission prompt, or a full
context window leave your Cline task hanging.** This is a sibling of
[claude-desktop-auto-resume](https://github.com/MichalCholajczyk/claude-desktop-auto-resume)
built for **Cline** — both the VS Code extension and the Cline desktop app —
with the same approach: it reads the interface like a screen reader (Windows UI
Automation). No screenshots, no OCR, no monkey-patching.

## What it does

Watches the window that hosts Cline. Every ~20 seconds it reads the webview's
accessibility tree and acts on the state it finds:

| State it sees | What it does | Option |
|---|---|---|
| `Resume Task` button | clicks it | *auto_resume* (on) |
| `Approve` / `Reject` permission prompt | clicks `Approve`, never `Reject` | *auto_approve* (off) |
| `Retry` button after an API error | clicks it with growing backoff (30 s × n, capped 10 min) | *auto_retry* (on) |
| Rate-limit / credit-limit notice | remembers the reset time and sends your message 1 min after the reset; no time in the notice → stops after a bounded wait (default 30 min) | always on |
| Task finished, nothing pending | sends your continue message after a quiet delay (3 min) | *auto_continue* (off) |

It never types into a task that is mid-turn (a visible Stop button or a
`running` status bar means busy), never presses Reject/Deny, holds still while
you use the mouse or keyboard, keeps the PC awake while a reset wait is armed,
and only one copy per window runs (mutex claim, like the original).

## Goal mode

Type a goal in the panel's **Goal** box. The first message the watcher sends is
wrapped:

> Work toward this goal: …
> When the goal is fully reached, end your message with exactly: GOAL REACHED

The watcher keeps the task going, counts its sends, and **stops the moment the
agent ends a message with the marker** — or at the safety cap (`goal_max_sends`,
default 30 per chat). Marker and cap are configurable.

## New chat when the context fills — auto handover

Cline exposes no context meter, so the trigger is the wording the app and API
produce when the window is full (`prompt is too long`, `context window …
exceeded`, `auto-compact`, `context low`, …) — matched in the **last assistant
message only**, so quoted wording from older turns cannot false-trigger it.

Tick **auto_handover** and on a full-context signal the tool:

1. asks the agent for a compact HANDOVER (goal, done, next, gotchas) and waits
   for it to end with `HANDOVER READY` (up to 5 min),
2. lifts the handover text out of the transcript,
3. clicks **New session**, pastes the handover into the fresh chat with your
   goal attached, and keeps watching there — the total send budget remains in force.

Failed handovers retry once, then give up and log the handover text so nothing
is lost. Long messages are delivered by clipboard paste: newlines and
UIA-special characters survive a paste, which typed chunks could not
guarantee.

## Dry run first — nothing typed, nothing clicked

Tick **Dry run** (or set `"dry_run": true` in the config) and press **Start**.
Everything works exactly as before — scanning, state detection, decisions —
except every click and every send is logged as
`DRY-RUN: would click …` / `DRY-RUN: would type … as you` instead of happening.
When the log looks right, untick Dry run and the same actions go live.

## Different chats, several windows

- The chat **open in the window** is the one the watcher acts on.
- To check many chats at once, run the sweep — it walks the sidebar, opens each
  chat, reports what it would do, and (optionally) returns to a chat of your
  choice. Only sidebar navigation is clicked; nothing is typed into any chat:

  ```powershell
  py tools\dry_run_sweep.py                          # visit up to 5 chats
  py tools\dry_run_sweep.py --max 10                 # more chats
  py tools\dry_run_sweep.py --return-to "my task"    # end on a given chat
  ```

- Several windows at once: VS Code can open multiple windows each hosting
  Cline, and the Cline desktop app counts as one more. Start one copy of this
  tool per window — each claims a different window, so no two copies ever drive
  the same one.

## Install and run

- Windows 10/11, Python 3.10+ (`py --version`), Cline signed in.

```powershell
git clone https://github.com/<you>/cline-auto-resume.git
cd cline-auto-resume
.\run.bat          # installs uiautomation if missing, opens the panel
```

or by hand: `py -3 -m pip install --user uiautomation` then
`py -3 cline_auto_continue.py`.

In the panel: pick the window, tick the options you want, edit the message,
press **Start** (a 3-second countdown first, so you can let go of the mouse).
**Resume now…** sends the message immediately; **Stop** stops watching.
Settings persist to `cline_auto_continue_config.json`, the log to
`cline_auto_continue.log`.

## Test it

```powershell
py test_cline.py                       # regression checks, no live UI Automation needed
py tools\probe_cline_ui.py list        # which Cline host windows are visible
py tools\probe_cline_ui.py dump code   # the real control names the matcher uses
py tools\gui_smoke.py                  # builds the panel headlessly, closes it
```

`dump` also prints a one-line detection verdict (`prompt=… approve=… retry=…
resume=… busy=… limit=…`) for the webview it recognises. Run it while a task is
waiting for approval, after an API error, and while rate-limited — those are
exactly the states the watcher acts on. If a Cline update renames a button or
the composer placeholder, `dump` shows the new name and every pattern lives in
one place (`APPROVE_NAMES`, `RETRY_NAMES`, `RESUME_NAMES`, `STOP_NAMES`,
`PROMPT_PLACEHOLDERS`, `LIMIT_PHRASES`, `CONTEXT_PHRASES`).
[docs/UIA-NOTES.md](docs/UIA-NOTES.md) records the control names observed in
the current Cline desktop app. Operational reviews live in
[docs/OPS-REPORT-20261209-15H.md](docs/OPS-REPORT-20261209-15H.md).

## Notes and limits

- The reset time is parsed from the notice text (`Resets at 2:40 PM`,
  `try again in 4:30`, `for the next 45 seconds`, weekday forms). A notice with
  no parseable time waits until the notice disappears, for at most the configured unknown-limit wait (default 30 minutes), then stops instead of retrying blind.
- Cline's own **Auto-approve** setting does the same job as *auto_approve*
  natively and is the better tool when you trust a task; this option exists for
  prompts you did not pre-authorise.
- Detection is text-based, and the transcript signals are scoped to the last
  assistant message. A chat that quotes error wording in its *final* message
  can still look like a notice — the phrase shapes (limit+reached) make that
  unlikely.
- Like the original, this drives the real mouse and keyboard for clicks and
  typing — leave the machine alone while it works, and it returns the favour.

## Hardened nightly workflow

Dry run is now the default. Select the actual Cline host. The watcher has a total run budget (360 minutes by default), bounded retries and exact final-line goal markers. Busy state and quota notices take priority. The total send cap survives handovers. Unreadable or nonempty drafts are not overwritten. See [model fallback](docs/MODEL-FALLBACK.md) and [JobScraper handhold prompt](docs/JOBSCRAPER-HANDHOLD.md). Experimental model switching needs an actual desktop canary. No independent receipt or goal verification is implied.

## Chrome and RAM monitor

The panel samples global Chrome process count, processes with a main window (not the exact window count), summed working sets (may double-count shared memory), and available physical RAM every 30 seconds on a separate thread. Two consecutive readings below 1,200 MiB produce a warning. Missing/failed samples display unavailable, not zero. This is advisory telemetry, not orphan detection or a process killer. It never reads browser command lines, URLs or window titles. Use JobScraper's ownership-aware cleanup only after checking live workers. Set monitor_chrome, resource_interval_s and minimum_free_ram_mib in the ignored config while the panel is closed. `py resource_monitor.py` gives a local one-shot reading. `py -m unittest test_resource_monitor` runs synthetic tests. See https://www.chromium.org/developers/design-documents/multi-process-architecture/ and https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.management/get-process?view=powershell-5.1.

### Window picker and deeper memory diagnostics

The picker excludes the known Tauri/Tao helper classes seen in the desktop app, labels real hosts, and requires an explicit selection if several remain. Select the correct conversation inside the desktop host; this is not per-chat identity tracking. Options use themed checkbuttons with explicit ON/OFF text. Start captures current options and the selected HWND. The memory panel also displays total RAM, estimated physical usage and five largest process-name groups by private committed memory (not physical RAM). No process is terminated. Avoid indiscriminate working-set trimming or standby-list purges: they can increase paging without fixing leaks. Close unused apps gracefully and let JobScraper's ownership-aware worker close its own completed browser contexts. For an interactive view use Task Manager (`taskmgr`).

## 15-hour continuous-run preset

Stop watching, then choose **15-hour preset**. It applies to existing saved configurations: 900 minutes, 500 sends, 30-second idle, 10-second scans, three API retries, ten maximum handovers and a 1,400 MiB advisory RAM threshold. Confirm FreeInference only if that provider is active. Your goal, continuation message, checkpoint path and model labels are preserved. Dry run is ON; permission auto-approval, experimental fallback and auto-handover are OFF. After a successful disposable-chat canary, explicitly enable live actions. The Night / model settings dialog exposes editable timing and retry controls. Automatic handover requires an existing sanitized checkpoint and a real desktop canary. The startup log reports effective timing. Existing goals or instructions may contain an earlier deadline: update them yourself if desired. Runtime is a maximum, not a guarantee of uninterrupted work; the watcher does not cancel a running turn at its deadline, enforce memory limits, automatically kill processes, verify a goal independently or recover a frozen UIA thread. Select and keep the intended chat open. Do not grant an external provider access to private application data.

### Composer focus recovery

Cline Desktop can expose the composer as a ComboBox whose editable descendant, rather than the wrapper, owns keyboard focus. The sender checks actual focused UIA runtime identity and ancestry, attempts bounded focus acquisition, verifies the editable field is empty and confirms exact readback before Enter. A proven pre-write focus failure defers for 15 seconds, with a three-attempt cap. Any uncertainty after writing still stops, leaving the draft untouched. The panel shows stopped/uncertain status rather than a stale idle message. This does not yet pin a specific conversation ID; real desktop canary remains required.

## Overnight incident recovery (December 9)

Temporary foreground loss no longer ends the watcher: after three proven pre-write deferrals it pauses without typing, and resumes only when the selected host is foreground and input quiet. A delayed acknowledgement remains observation-only until fresh evidence or the run deadline; it is never blindly replayed. Missing accessibility is visible and resets the idle timer. Synthetic test logs are isolated from the production log. The resource probe has a 15-second bounded subprocess timeout; unavailable samples remain unavailable rather than crashing its standalone diagnostic. A frozen native UIA call still requires an external watchdog; an actual conversation ID is not pinned. See the operations report for evidence.

### UI Automation heartbeat

The Tk panel independently checks the COM worker heartbeat. If a monitored worker is stuck for 60 seconds, it latches the stop event and displays a clear stalled status. Late native returns cannot rearm it; inspect any pending draft or send before reopening the panel. Legitimate handover polling renews its heartbeat. This detects hangs while the GUI is responsive; it cannot cancel a native call already in progress and is not an external process supervisor. No automatic restart after uncertain input. For native session IDs the migration target is Cline's documented SDK `ClineCore.list/get/send` with Hub backend; test installed version and shared session visibility using a disposable chat before enabling a native sender. CLI headless resume has reported compatibility failures, so do not assume `--id --json` works on every installed build.

### Optional persistent campaign limits

In Night / model settings enter an operator-chosen unique campaign ID, then use the same ID only for the same inspected chat and goal. Blank preserves the existing per-run mode. Live runs store a hash, fixed deadline, caps, counts and a pending flag in `cline_campaign_budget.sqlite` (ignored by Git). Dry runs do not consume it. Restart does not replenish the original allowance. The watcher records intent before sending, refunds only a proven pre-write deferral, and leaves uncertain sends blocked. Do not delete the database or choose a new ID to work around an ambiguous send. If blocked, inspect the chat and keep it stopped; no automatic replay is provided. This is a campaign mutex and budget, not a native conversation lock; the operator must select the same intended chat after restart. Handover also consumes durable allowance. A wall-clock rollback blocks the budget. The manual Resume button obeys the runtime and send cap too.

### Opt-in external panel watchdog

Run `run_supervised.bat` instead of `run.bat` after closing the existing panel. The supervisor watches a private, token-bound heartbeat and restarts only its own Python panel process at most three times, with bounded backoff. A normal Close ends supervision. It never terminates Cline, never sends input and reopens **idle**. Inspect any draft, pending send, and intended chat before pressing Start. This deliberately does not auto-rearm after a freeze.

### Native Cline identity compatibility probe

The official Cline SDK documents `ClineCore.create({backendMode:'hub'})`, `get(sessionId)` and `send({sessionId,prompt})`. See https://github.com/cline/cline/blob/main/docs/sdk/reference/cline-core.mdx. The optional `tools/native-session-probe.mjs --session-id ID` checks an explicitly selected disposable session via an already installed `@cline/sdk`; it prints a hash, not session contents, and does not send. No dependency is installed automatically. Actual installed SDK compatibility, shared desktop session visibility and terminal event handling need local canaries before a native sender can replace UI Automation.

### Native transport canary (experimental)

After closing the UI watcher, select an idle disposable chat with no other controller. Use Node 22.13+ and an already installed compatible SDK: `node tools/run-native-canary.mjs --session-id ID --disposable-canary`. The fixed prompt requests only CANARY_OK, the client refuses tool approvals, verifies exact session identity and idle metadata, subscribes to filtered events, writes a durable unique intent before sending, and requires both a completed response and the exact new persisted user message. No message contents are logged. A failed or ambiguous send stays pending across restarts. Only one attempt per disposable session is permitted. Do not use with an active campaign or private data. Status/message schemas and Hub visibility require the real local canary; concurrent desktop input is not atomically fenced by the SDK. This is not yet a production looping sender or a replacement for the existing UI controller.

### Recovering an uncertain native canary

With the UI watcher stopped, run `node tools/audit-native-canary.mjs --session-id ID`. The SQLite journal is opened read-only, and the original prompt is matched by hash in the explicitly pinned session's persisted history. Output distinguishes no intent, missing prompt, duplicate prompt, observed prompt and observed terminal reply. An observed reply is evidence for operator review, not permission to resend or automatic proof of SDK completion. Pending intents remain pending across all audit outcomes. No message content or session ID is printed. See the ClineCore `get` and `readMessages` contract: https://github.com/cline/cline/blob/main/docs/sdk/reference/cline-core.mdx.
