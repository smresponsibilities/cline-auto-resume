# Experimental model fallback

Disabled by default. Configure exact visible model labels in the local ignored config after probing your actual Cline build. Example keys:

```json
{
  "dry_run": true,
  "auto_continue": true,
  "auto_approve": false,
  "max_run_minutes": 240,
  "max_retries": 3,
  "goal_max_sends": 30,
  "freeinference_daily_reset": true,
  "auto_model_switch": false,
  "model_fallback_labels": ["EXACT CURRENT LABEL", "EXACT FALLBACK LABEL"]
}
```

Probe the actual current Button/ComboBox and option ListItem/MenuItem/RadioButton labels. Enable fallback only after a disposable chat canary. The implementation requires unique exact labels and readback; it does not edit provider credentials. Unknown or ambiguous controls stop rather than guessing. Readback does not prove tool calling. FreeInference daily quota is account-wide and resets at midnight UTC (05:30 IST), not when models change.

Select the actual chat host, not helper windows. Do not change chats while watching. Stop does not cancel a running Cline turn. Use dry run first. Do not enable generic auto-approve for sensitive operations. Remaining work: verify real UIA layouts, session identity inside the same window, clipboard preservation, durable restart state, external watchdog for blocked native UIA calls, and independent goal evaluation. A separate sanitized checkout is not a security boundary. See [JobScraper prompt](JOBSCRAPER-HANDHOLD.md).

The panel now has **Night limit / model fallback settings**; stop watching before editing it. The exact-label control path remains experimental. The send cap also applies with no goal. Continuations wait for a busy signal or a changed assistant transcript before another send; if neither appears in 120 seconds, inspect the session before restarting.
