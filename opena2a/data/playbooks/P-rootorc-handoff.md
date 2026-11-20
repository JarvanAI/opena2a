# P-rootorc-handoff

Use the CLI from a verified Orca terminal. Prepare one plan per Registry
rootorc with `opena2a rootorc backup --terminal <rootorc-handle>`.
Review the ordered candidates and confirm with `opena2a rootorc backup
--confirm <plan-id>`. Any verified Registry rootorc can approve. In the
Human path ask once and submit the explicit consent in the same terminal
with `--approved-by human --asked-at <UTC-time>`. The same scoped approval
covers preparation at 90% over five hours or 95% for the week and takeover
after exhaustion. Use `--revoke <plan-id>` to stop forward progress.

Inspect `claude_quota_stale` when Orca's observation is older than the
configured freshness window. Wait for a current, attributable reading
before launching. Each backup gets a dedicated tab in the original
worktree. For isolated agy, follow the login and trust preflight in
P-agyw-launch. Use the already configured profile; paused accounts remain
excluded from candidate selection and the launcher rechecks the pause.

Use `opena2a rootorc backup --list` to find local plan receipts and
`opena2a rootorc backup --status <plan-id>` to inspect a specific plan.

At `rootorc_backup_ready`, the original rootorc writes a private envelope
with `opena2a handoff handoff --summary '<summary>' --output <private-file>`.
From the original terminal register it with `opena2a rootorc handoff --plan-id
<plan-id> --file <private-file> --after <public-turn-id>`. A verified checkpoint
can be recorded on its own with `--after`.

When Claude is confirmed exhausted, run `opena2a rootorc takeover --plan-id
<plan-id> --prepare` from the independent backup. Read the packet with
`--read --digest <digest> --offset <offset> --limit 6000` until the receipts
cover the advertised character count. If the envelope or checkpoint is
missing, read the available public dialogue. The daemon sends a Human alert
for that case, and the existing approval covers the takeover.

From the backup run `opena2a rootorc takeover --plan-id <plan-id> --commit`.
The CLI checks the Run, moves its coordinator, updates the canonical Registry
binding and reads both back. Following an uncertain reply, inspect
`opena2a rootorc backup --status <plan-id>` and the two current bindings.
Use the same commit from the backup for an approved partial recovery. A
conflicting third-party binding needs review. The acting backup remains in
place when Claude quota resets.

D43 allows one wake prompt in the idle, empty composer of the independently
launched and plan-bound backup. The daemon verifies the tab title,
incarnation and ownership, then submits the fixed takeover command once.
A blocked, ambiguous or unsafe prompt moves to Human handling. The Human
channel receives `rootorc_takeover_due` whether submission succeeds or
requires an operator.

If the Run binding moved and the Registry update failed, inspect the two
recorded sides with `opena2a rootorc backup --status <plan-id>`. Use
`opena2a rootorc takeover --plan-id <plan-id> --reconcile` for fresh readback,
including after expiry or revocation. This writes the observations to the
private plan journal. When the Run points to the verified replacement and
the Registry still points to the predecessor, the original verified terminal
can run `opena2a rootorc takeover --plan-id <plan-id> --rollback` to restore
the Run. Completed takeovers stay in place. An unexpected binding is
reported as a conflict for rootorc or Human review.
