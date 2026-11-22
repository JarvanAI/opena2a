---
name: agy-global-switch
description: Coordinate an approved JAR-51 switch of the default agy HOME and recover the original Orca tabs. Use for an explicit global agy account switch and for the interactive steps reported by opena2a agy switch.
---

# agy global switch

Run the CLI on the local Orca host. Begin with a read-only preview for the requested target placeholder.

```sh
opena2a agy switch --to '<agy-free>' --plan --json
```

Confirm with Human which HOME scope is intended. Use `default-home` for the default CLI account. `all-agy` also concerns isolated sessions and their P3 routing. Refer to `P-agy-global-switch` for the version and observation requirements. This procedure uses a maintenance window in which operators stop starting affected agy processes.

For all agy work, add `--scope all-agy --pause-until <YYYY-MM-DD>` to the preview and the foreground plan. Review the old and proposed pause dates. Preserve profile mappings, tracking, and any longer existing pauses. On the selected date, P3 reevaluates the accounts under its usual rules. After checkpoint A and preparation, call `--step exit --tab <tab-ref>` for each affected isolated session and wait for `operator_exit`. The authorized operator then closes or migrates the session. Use `--step check-exit --tab <tab-ref>` to confirm the old process is gone. Target-account isolated sessions can stay. Rootorc handles cross-HOME migration and any isolated recovery.

Remove `--plan` to keep a plan executor open. If the initiating terminal will also issue step commands, run the executor as a background job in that same shell and keep it running. Refer to sessions using the returned anonymous tab references. Map those references through an approved local operator. Keep raw argv, paths, conversation IDs and rendered screen contents in the local verification environment.

Use `opena2a agy switch --plan-id <plan-id> --step status --json` for the current state and next steps. For `observe` session state, an authorized local operator checks the idle prompt, active turns and pending confirmations. A prompt with no active turn or pending confirmation can be idle alongside a background timer. The plan's initiating terminal or a registered rootorc records the current evidence with `--step check-idle --tab <tab-ref> --evidence idle|timer|stalled`. Wait for active turns to finish. Escalate a timeout, a changed binding or an unknown state to rootorc.

At checkpoint A, review the plan's target, scope, affected tabs, route changes and steps, including conditional import and rollback. Any rootorc with a verified Registry binding can run `opena2a agy switch --confirm <plan-id> --json` from its registered Orca coordinator terminal. One approval covers the whole plan.

If the plan has no rootorc approval, the executor asks Human “是否授权这次切换” after showing the plan. Record the UTC time when asking. Use `opena2a agy switch --confirm <plan-id> --approved-by human --asked-at <UTC_TIMESTAMP> --json` from the same verified local Orca terminal only after asking Human and receiving an explicit yes. Human can answer in plain language. The executor supplies the plan ID and sends the question time in `YYYY-MM-DDTHH:MM:SSZ` format. The private manifest records the terminal and question time. If `--asked-at` is omitted, the CLI records the confirmation time.

For D48 proxy approval, include `--operator-proxy` in the preview, the
foreground plan, and the Human confirmation command. Rootorc notifies Human
through Feishu before the first Human tab exits. Review the anonymous count
and preflight codes. `sessions_unmanaged` blocks the entire switch.
`menu_open`, `folded_paste`, `draft_unreadable`, and
`draft_input_unavailable` identify tabs that need Human attention before
exit. Human closes the menu in the reported tab. `waiting_idle` means the
executor is waiting for an idle TUI with no queued input, running background
task, or confirmation. The executor rechecks the group and each tab. Human
handles pending confirmations.

For an immediate stop, run `opena2a agy switch --revoke <plan-id> --json` from a registered rootorc, the verified initiating terminal, or the terminal that recorded Human's approval. Stop forward actions when the plan is revoked. Check `status` before manual input, account work, or closing an isolated tab. If an external write was already submitted, verify its outcome before starting rollback. Recovery can still return to the original account and routes. A revoked, expired or changed plan requires fresh inventory and approval for another switch.

## Exit the original sessions

The active plan writes a private mapping and restore manifest under the OpenA2A data directory in `agy-switch/<plan-id>.json`. Use the mapping locally to identify the original tab and process before operating.

For the proxy plan, use `exit` and `check-exit` in order for each tab.
The executor saves fully readable drafts in memory, clears input and checks
its guarded two-step `/exit`. Leave the executor running. If the idle
deadline expires after a partial exit, the executor enters recovery on the
original account even without a client. Use `status` to check recovery
and report missing account evidence or any unknown exit to Human. Use the
steps below for tabs that require their operators.

1. After checkpoint A, call `--step exit --tab <tab-ref>` on the approved plan. For a verified Dispatch with an empty composer, the command can submit `/exit`. Otherwise it returns a reason for operator action. If the result is unknown, check the process and shell before attempting any further input.
2. Confirm the active turn has finished and inspect the input privately. If you see `[Pasted text #N +M lines]`, pause and ask Human to preserve or deliberately submit the original input. Start a fresh inventory if the session changes. An unresolved default-HOME session blocks the account switch.
3. For readable drafts, use only a verified local input channel that holds the complete pre-Esc draft in one process's memory through recovery. Keep the content out of model context, tool output, logs, command arguments and files. Otherwise ask Human to hold and restore the draft locally. Use Esc to clear only after capture, then check the composer is empty. Restore from the capture made before Esc if the redraw removed an extra line. Pause on uncertain draft boundaries or missing capture.
4. If the CLI returns `exit_banner_review` after Orca reports `agent_prompt_blocked`, have rootorc confirm that a dismissed mode banner left a stale marker and that no confirmation is active. The authorized operator verifies the tab, the foreground process and that the composer is empty before writing `/exit` without Enter. Verify the composer holds only `/exit`, then send Enter separately. Pause on a changed binding, new input, an active confirmation or an unknown submission result. For an unknown result, verify the process and shell before any further input.
5. Keep the tab open. Call `--step check-exit --tab <tab-ref>` to verify the original process has gone and its original shell is foreground. Resolve outstanding exits before any account write. If only some sessions exit, keep the original account and coordinate recovery of those sessions with rootorc.

## Account steps and rollback

After checkpoint A and before the first exit, call `--step prepare`. The executor checks the isolated credential's identity, tool versions and available quota. After all exits are verified, use `--step import` when preparation reports `import_required`. The import leaves activation alone and checks that the registry set is unchanged.

For all-agy scope, run `--step routes` after verifying exits and before the switch. This applies the reviewed pause dates. Run `--step switch` followed by `--step verify`. A `switch_unknown` receipt means inspect and verify the existing result. Use a new plan for another write attempt. A successful verification compares real credential identity, available models, remaining percentages and future reset times. If the command returns `quota_operator`, rootorc compares the current default-HOME agy and agy-auth readings privately and can report the match with `--evidence quota-matches`. Report only the outcome. On `usage_probe_failed`, pause and refer authentication or proxy recovery to rootorc.

Run `--step routes` again for all-agy scope after verifying the target or rolling back and before restoring tabs. This refreshes the agy cache and checks route eligibility and active identity. During the pause, review the primary and alternates for affected roles. Retry only the verification step after a failed refresh. A changed accounts file requires rootorc review before another config write.

Use the preapproved `--step rollback` after confirming all affected agy sessions have exited. It verifies the former account under the same identity and quota comparison rules. If the account and pause dates are still unchanged, use `--step verify-original` before recovering a partially exited batch. At checkpoint B, report the failed verification, rollback result and any changed acceptance criteria to rootorc before starting another plan.

## Recover and continue

For a proxy plan, use `restore` and `check-restore` for each tab. The
executor checks the restored agy process and verifies its draft after
refilling it without Enter. A `restore_pending` result allows another
readiness check. On `draft_restore_review`, use the returned handle and
keep the executor running. A later check reads the composer and activity
without resending the paste. The executor retains unverified drafts in
memory even if the plan times out or is revoked. Revocation cancels proxy
input. Human tabs under proxy approval receive no continuation.

1. Use `--step restore --tab <tab-ref>` on each verified exit. For `operator_restore`, have the authorized operator reopen agy in the original tab and directory, using the private manifest's original arguments. Add `--conversation <id>` only if the original command lacked it. Pause for onboarding, trust, missing models or unknown history. If a model no longer exists, rootorc can coordinate a manual restart with a verified replacement and check the old history before deciding how to continue.
2. Check the expected original history and the current prompt. If a draft was held, refill it from the same private memory channel without Enter, verify it remains unsubmitted, and release the memory copy. For any tab that reported `draft` or `folded_paste` during exit, send `--step check-restore --tab <tab-ref> --evidence draft-restored`, including when Human handled the input locally and the composer is now empty. This blocks automated continuation. For other tabs with an empty composer, use `history-ready`, `history-unfinished`, or `history-timer` for verified unfinished work that also lost a timer.
3. For verified unfinished work on the target account, the coordinator of the original Dispatch's Run calls `--step continue --tab <tab-ref>` to attempt mail first. On `mail_coordinator_required`, hand this step to that Run's coordinator. If the runtime omits the composer state, the authorized operator can verify an empty composer and report `--evidence composer-empty`. Human-opened tabs and rootorc's terminal receive notification only.
4. For a definitive `mail_failed`, recheck the Dispatch and its empty composer. The command claims at most one terminal fallback for this switch and may submit it or return `terminal_operator` for the verified operator. With that receipt, recheck the current input and submit “继续” once. Include the instruction to recreate a timer if the plan recorded `history-timer`. Unknown delivery is a status check, not a second attempt. Confirm actual progress using `--step check-continue --tab <tab-ref> --evidence progress-observed` after observing the recovered turn.
5. For rollback after a partial restore, use `--step exit-restored` and `--step check-exit` for each restarted process before `--step rollback`. Use the same draft and protected-tab steps. Then restore on the verified former account.

Record remaining manual work and send `--step finish` once recovery is verified. This releases normal launch restrictions. Keep the foreground executor running through credential observation.

## Observe credentials

The executor samples after the switch or rollback, after recovery, and every five minutes until at least one hour has passed. Use `--step observe` to inspect or refresh the observation. `observing` means confirmation is pending. An interrupted executor or a missing sample reports `observation_missing`. If rootorc needs another switch urgently, use `--step stop-observation` to close the current watch with that incomplete status.

On `writeback`, notify rootorc using the plan ID, time and fixed status. The executor holds affected launches under the approved scope. Review the active identity and use the approved rollback or a new recovery plan if needed. After verifying the recovery, rootorc can run `opena2a agy switch --plan-id <plan-id> --step release-hold` for the plan that raised the hold. Use `--step status` to review archived receipts before taking further action.

For a runtime quota event, bind the plan with `--event-id <event-id>` when starting it. a2aops can read the same event's fixed receipt through `agy_switch_status` and ask Human for the plan decision when rootorc approval is absent. Record the decision and run the steps through the verified local Orca CLI.
