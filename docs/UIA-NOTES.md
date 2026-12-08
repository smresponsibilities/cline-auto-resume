# UI Automation notes — what the Cline interface is called

Observed through UI Automation while building this tool (December 2026 builds
of the Cline desktop app and VS Code). When detection breaks after an update,
run `py tools\probe_cline_ui.py dump code` and compare against this list — the
matchers all live in `cline_auto_continue.py`.

## Host windows

| App | Exe | Notes |
|---|---|---|
| Cline desktop app | `cline-app.exe` | Tauri. Top-level classes seen: `Tauri Window`, `bot.cline.app-sic`, `Tao Thread Event Target`. The helper windows expose **no document at all** — the watcher falls through to the one whose tree holds a page. |
| VS Code | `code.exe`, `code - insiders.exe` | Classic `Chrome_WidgetWin_1` main window; the Cline extension renders as a `DocumentControl`. |

Chromium/Tauri build the accessibility tree only when a client asks. The tool
wakes it by querying every `Chrome_RenderWidgetHostHWND` child first, then each
document's text pattern — otherwise a long-idle window reads as empty.

## Controls the watcher matches (Cline desktop app)

| Control | Observed name | Used for |
|---|---|---|
| `ComboBoxControl` (wide, bottom) | "Agent is working... submit to queue another message" while a turn runs; task-placeholder wording when idle | the composer (`find_prompt`) |
| `ButtonControl` | "Stop agent" | busy — a turn is running |
| `StatusBarControl` | "running" | busy — second signal |
| `ButtonControl` | "Approve" (always beside "Reject") | permission prompt |
| `ButtonControl` | "Retry" | API error |
| `ButtonControl` | "Resume Task" | interrupted task |
| `ButtonControl` | "Proceed while running" | queue-next-message affordance |
| `ButtonControl` | "New session" (chat view, top) | fresh chat for the handover |
| `ButtonControl` | "New", "Cline home" (sidebar) | navigation |
| `ButtonControl` | "Copy assistant message" (one per turn) | anchors `last_assistant_text` |
| `ButtonControl` | "Delete <title>" (one per sidebar row) | excluded from session rows |
| `TextControl` / `DocumentControl` | transcript text | limit / context / goal / handover wording |

An Approve is only treated as a prompt when a Reject sits beside it — settings
prose contains approve-like words but never a Reject next to it.

## Text signals

- **Limit**: "Rate limiting active for the next 45 seconds", "credit balance is
  too low", "429 Too Many Requests", "usage limit reached" — with reset times
  in the shapes `Resets at 2:40 PM`, `try again in 4:30`, `for the next
  45 seconds`, `Resets Mon 6:00 PM`.
- **Context full**: "prompt is too long", "auto-compact", "context low",
  "context window exceeded".
- **Goal done**: the configured marker (default `GOAL REACHED`) at the end of
  the last assistant message.
- All of the above are matched in the **last assistant message only**
  (`refine_state`); earlier turns keep quoting such wording forever and would
  false-trigger otherwise — the tool's own development conversation proved
  exactly that.

## VS Code extension specifics

The composer is a plain textarea (`EditControl`) whose placeholder changed
across versions ("Type a task...", "What can I build for you?"). Detection
falls back to the bottom-most wide EditControl, which is always the composer.
