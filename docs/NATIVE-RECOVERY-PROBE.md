# Native campaign recovery probe (read only)

No production native controller is enabled. The fixture campaign journal and
the separate disposable-session canary remain distinct. This probe opens the
existing campaign SQLite file read-only, verifies the exact SessionRecord
sessionId twice, compares journal snapshots, and classifies persisted prompt
evidence without outputting message text. It cannot authorize continuation,
clear a pending intent, claim ownership, or send through a fallback.

```powershell
node tools/native-recovery-probe.mjs --journal "D:\private\campaign.sqlite" --campaign "night" --session-id "verified-id"
```

Up to three read-only connection/audit attempts with jittered delay; total CLI
deadline 30 seconds. A matching adjacent assistant response is only observed
evidence, not proof of a completed task. Check the session and journal locally
after an ambiguous operation. No automatic recovery or session reattachment
is authorized.

SDK references: https://github.com/cline/cline/blob/main/docs/sdk/reference/cline-core.mdx
and https://github.com/cline/cline/blob/main/.agents/skills/cline-sdk/references/clinecore/api.md .
Current FreeInference documentation confirms daily cost quota resets at
00:00 UTC (05:30 IST): https://doc.freeinference.org/models and
https://doc.freeinference.org/integrations . A different model does not establish
a fresh account-wide quota. Respect provider notices and stop on authentication
or permission failures. Actual installed SDK/Hub compatibility still requires
the separate explicitly approved disposable canary.
