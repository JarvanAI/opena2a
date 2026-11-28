# P-agy-global-switch

The release uses Plan B. The global procedure was tested with agy-auth 0.5.0,
agyw 0.3.0, agy 1.5.13 or 1.5.14 and Orca 1.4.263. Other versions are tried,
not refused: each step checks its real result. An unreadable screen or a
failed verification stops with its result code.

## Plan B — isolated worker for new work

1. Review the event with `opena2a events show <event-id>`. The advice points to
   `P-agyw-launch` when the global procedure needs review.
2. Use `opena2a recommend` for the original role and kind of work. Choose a
   compatible account with known remaining quota and a configured isolated profile.
3. Follow `P-agyw-launch`. Complete Human bootstrap and trust in the target
   directory, then start a fresh worker with the `opena2a agy-launch` entry
   point. The original tab continues with its own account.
4. Verify the new Dispatch started with the intended isolated identity.
   rootorc hands off any pending work and records the new dispatch using
   `opena2a report`.

If launch fails, check the dispatch receipt before retrying. Clean up only
an unused terminal created for the current attempt. The original tab and
isolated profile remain available for rootorc review.

## Plan A — case-approved restart switch

The first live run on 2026-11-20 restored eight conversations in their
original tabs. See the [live runbook](../../../docs/guides/agy-global-switch.md).
General enablement remains subject to the JAR-51 checks below.

For a case approved by a registered rootorc or Human, the `agy-global-switch` Skill coordinates the
OpenA2A steps. Use `opena2a agy switch --to '<agy-free>' --plan --json`
to review the affected sessions and blockers. The foreground plan shares
its approval and receipts with its step commands. Run live checks through the
approved operator and record which tool versions and evidence are available.

### Preflight

1. Confirm whether Human wants a default-HOME switch or all agy work on one
   account. The CLI switch affects the default HOME. For all agy work, plan
   an approved `paused_until` date for the other accounts and have their
   operators close or migrate existing isolated sessions. Keep profile
   mappings and tracking settings. Recommendation eligibility returns on
   the pause date. Coordinate the route change with the launch restriction
   during the switch.
2. Inventory all agy processes by their actual HOME. Match each process
   through its parent chain to its Orca tab and shell. Save a private
   `0600` restore manifest with each default-HOME tab's worktree, original
   arguments, conversation ID and prior activity. Resolve the ID from
   startup arguments or agy and Orca session records. Flag drafts, folded
   pastes and pending confirmations. With `account_home_unknown`, use
   session-scoped handling. Escalate unresolved IDs or mismatched tabs.
3. Confirm the target's needed quota pools. If the saved snapshot returns
   `forbidden`, confirm the target is usable in its isolated HOME and include
   the conditional import in the plan review.
   When Human has manually switched the default HOME while original agy
   sessions are still open, those sessions can refresh and write back the
   original account. Check `agy-auth status --json` and verify the active
   identity before creating a plan. Leave the account in place for the
   planned switch.
4. Wait up to 30 minutes for live work to finish. A quota-stopped turn at an
   idle prompt can proceed. An idle prompt with an agent timer such as
   `1h timer running` can also proceed when there is evidence that no turn or
   confirmation is pending. Record the timer for re-creation after recovery.
   Escalate real activity, ambiguity, timeouts or inventory changes.
5. At checkpoint A, obtain one approval covering the plan and its scope
   under D36 before the first exit. Any verified registered rootorc can
   approve. When rootorc approval is absent, ask Human and record their
   explicit approval through the local CLI as described in the Skill.
   Fence new launches and revalidate the inventory. Human and rootorc
   terminals require their operators. Use `--revoke <plan-id>` to stop forward
   actions and leave rollback available.

### Human-approved proxy

Add `--operator-proxy` to the read-only preview and the foreground plan to
request tool-assisted exit and recovery of Human-opened default-HOME tabs.
The preview shows the requested scope and affected count. Confirm that exact
plan with `--confirm <plan-id> --approved-by human --operator-proxy` after
Human approves it. Before the first Human tab exits, rootorc notifies Human
through Feishu. Isolated-HOME tabs still require their operators.

All default-HOME agy processes must match connected local Orca tabs. Before
the first exit, the tool checks the full batch for an idle TUI, no queued
input, no running background task, and no confirmation prompt. The tool
rechecks each tab before exit. The proxy preview reports a per-tab reason
code such as `agent_state`, `activity_marker`, or `output_changed`.
`idle_without_agent_state` means the pinned composer and a stable output
timestamp establish idle when the pane is absent from Orca's agent list.
A preview reason of `menu_closable` reports a menu the tool can close after
Human approval. During the first approved check or before exit, the tool
sends one Esc to the verified tab and rereads its screen. It proceeds when
the normal composer and status bar return with the exact same draft or
empty composer and no confirmation prompt. Failed verification reports
`menu_open` and the tab handle. Folded pastes, unreadable drafts and pending
confirmations require operator attention.

For proxied tabs and eligible Dispatches, OpenA2A stores the complete draft
in executor memory and sends one SIGTERM to the verified agy process.
Exit verification requires the process to disappear, its shell to regain
the foreground and fresh output to show one `agy --conversation=<id>` hint
for the planned conversation or for another conversation stored in the same
HOME, which restore then resumes. Restore reuses the launch arguments, so a
model selected inside agy returns only when the operator selects it again. Stop on
`exit_review` or `exit_unknown` and coordinate recovery with rootorc.

The updater can replace the PATH binary while a session still runs the
old executable. OpenA2A checks the executable of each running process.
The parent tab waits with `child_process` while its `--bg-updater` child
runs. Shell restore resolves the current PATH binary again and pins it for
the resume command. Configured MCP stdio servers are idle children and do
not count as running work.

If a tab becomes busy after a partial exit, the executor waits until the
idle deadline. It then verifies the original account and restores the
already exited tabs on that account. This recovery starts even when no
client is connected. Check the plan status if original-account verification
needs operator evidence. Unknown input delivery and a pending confirmation
require Human review.

After resuming a conversation on the verified account, the tool refills a
saved draft with bracketed paste and leaves it unsubmitted. It verifies that
the TUI remains idle and shows the draft or its folded-paste marker. For
`draft_restore_review`, use the reported handle to inspect the original
tab. While proxy approval is active, `check-restore` can refill a verified
manual resume even if another tab requires review. The executor keeps the
draft in memory through timeout, rollback and revocation until verification
succeeds. Status lists the held draft's tab reference and handle along with
`--step check-restore --tab <ref> --evidence draft-restored`. Keep the executor
running. After revocation, use that step to verify a manual refill. The tool
sends no continuation to a proxied Human tab.

### Procedure

1. For tabs that require their operators, confirm idle and capture any
   readable draft in a verified local memory channel before signalling the
   verified agy process. Ask Human to preserve a folded paste before exit.
2. Keep the original tab open. Verify the exit before any account write.
   Automatic restore requires the original foreground shell to have no
   children, the output timestamp to match the verified exit, and its
   prompt to follow the matching resume hint. The prompt may end with a
   right-side status such as `✗ [143]` or a clock. The tool sends Ctrl+U by
   itself to clear pending input, rereads the bound shell, then sends the
   resume command with Enter. Extra output after the resume hint reports
   `restore_review` with `shell_input_leak` for the affected tab. Other tabs
   can be registered for manual restore. After restore, draft refill uses
   bracketed paste.
   agy's own soft wraps can become actual line breaks in the refilled draft.
3. For a stale snapshot, the approved operator uses
   `agy-auth import <isolated-credential-path>` without `--activate`.
   Compare the account count and set from `agy-auth list --json` before and
   after in memory. Verify the target's usage query succeeds and required
   pools have available quota. Stop for review on an unexpected account.
4. Confirm that no old default-HOME process remains. The approved operator
   runs `agy-auth switch <agy-free> --target cli`, resolving the placeholder
   locally. `switched_token_stale` means the registry identity matches and
   the credential needs a refresh. Run `verify` before restoring any tab.
5. In each original tab, restore the original directory and arguments with
   `--conversation <id>`, preserving an existing conversation argument.
   Check for the original history and a ready prompt. Refer missing context,
   onboarding and trust prompts to the operator. A long-lived agy process
   may show `unknown model key … model not found`. Restart agy in the tab
   with a verified model and try the original conversation. Refer any
   handoff to a new conversation to rootorc.

### Post-switch verification

- Verify activation against `agy-auth list --json` on agy-auth 0.5.0. Its
  `data.current.id` must name one active registry entry. Cross-check the email
  case-insensitively and require an unexpired credential in
  `agy-auth current --json`. If that output supplies an ID, it must agree.
  Verification checks the identity, runs `agy models` to refresh the token
  and then checks identity and expiration again.
  Report only whether the default-HOME identity matches the target. Compare
  remaining percentages per pool for same-period agy `/usage` and
  `agy-auth usage --all --json` readings.
  Verify future reset times and model availability with `agy models`.
  An unused window reports the query time plus the window length. Use
  fresh readings to compare remaining percentages and future reset status.
- Verify restored history and activity per tab. Refill readable drafts
  without submitting them. Only verified, unfinished Dispatches with a
  suitable input state can receive one “continue” through the D24
  mail-first flow and its restricted terminal fallback. Notify protected
  tabs so their operators can continue. Ask the agent to re-create any
  timer cleared by exit.
- For all-agy scope, refresh quota, then check the primary and alternate P3
  recommendations for representative roles and tasks. Confirm that only
  the target is eligible for agy work during the pause and that no
  former-account isolated session is still running.
- Record credential identity match and modification time immediately after
  switching, after restoring, and through at least one hour of observation.
  Recheck identity on any timestamp change. Escalate suspected write-back
  and preserve unresolved restore records for rootorc.
- With the CLI, `--step finish` releases the normal launch restrictions
  after recovery. Keep the foreground executor running and check
  `--step observe` for `observed`, `observation_missing`, or `writeback`.
  On confirmed write-back, coordinate recovery with rootorc before the
  operator releases the scoped hold.

### Failure and rollback

- If only some tabs exit, restore the exited tabs on the current account
  and escalate. An unknown switch result requires checking the active
  identity before any retry.
- For a failed target verification or approved rollback, apply the same
  idle and exit checks to any newly started default-HOME sessions. Switch
  back to the verified former account with `agy-auth switch <agy-pro> --target cli`.
  Verify the former account using the same identity, quota comparison and
  model checks, recording any existing quota exhaustion separately.
  Restore exited sessions and their unsubmitted drafts on the former
  account. Restore the original pause dates or their absence, refresh quota,
  and recheck recommendations.
  Repeat the credential observation. Keep unresolved restores with rootorc.
- Checkpoint B requires rootorc to review a failed verification and confirm
  the revised plan before another attempt. Keep tabs on the verified former
  account or follow the approved recovery order in the revised plan.

## JAR-51 evidence before enabling global recovery

The live run answered experiments 2–4 for the observed sessions. Use two
approved test accounts in a temporary agyw HOME and explicitly approved
disposable Orca tabs for remaining controlled checks. Verify file fallback,
keyring isolation, symlinks and environment overrides before testing. Every
resolved credential path must stay inside the isolated environment.

| Check | First live run | Remaining acceptance evidence |
| --- | --- | --- |
| Experiment 1 — old-process refresh | A default-HOME agy process refreshed its in-memory original credential and wrote it back about 66 minutes after the switch. | The default-HOME switch requires verified exit of every old agy process. |
| Experiment 2 — cross-account restore | All eight conversations reattached after switching. | Verify different project IDs in isolation where this distinction matters. |
| Experiment 3 — idle and reopen | The original tabs and history were recovered. An agent timer and a stale banner marker affected Orca's state. | Verify structured idle evidence and the guarded exit path with disposable tabs. |
| Experiment 4 — busy and partial recovery | Two interrupted sessions received one continuation each. Two readable drafts were restored, with probable loss of a folded paste. | Exercise true busy timeouts, pending confirmations, unknown state and partial exit recovery. Verify folded pastes pause for Human. |
| One-hour observation | Credential identity still matched at handoff. The record covers only the first few minutes. | Record at least one hour of identity and modification-time checks after restoring at least two previously working tabs. |

rootorc arranges the remaining checks and informs Human before testing. Use
Plan B for new work while general enablement remains under review.
