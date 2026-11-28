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

If Human already switched the default HOME manually while old sessions are
open, those sessions can write the original account back on refresh. Check
`agy-auth status --json` and verify the current account before creating a
plan. Leave the account in place for the planned switch.

For all agy work, add `--scope all-agy --pause-until <YYYY-MM-DD>` to the preview and the foreground plan. Review the old and proposed pause dates. Preserve profile mappings, tracking, and any longer existing pauses. On the selected date, P3 reevaluates the accounts under its usual rules. After checkpoint A and preparation, call `--step exit --tab <tab-ref>` for each affected isolated session and wait for `operator_exit` or `notify_only`. The authorized operator confirms an idle prompt, signals the verified agy process, and uses `--step check-exit --tab <tab-ref>` to confirm the old process is gone. Target-account isolated sessions can stay.

To migrate an isolated session, wait until `finish` releases the launch fences. Then run the following in its original tab and directory:

```sh
opena2a agy-launch --account '<target>' --model <model> [--effort <effort>] --conversation <id>
```

Take the model from the session's status line. It copies the stopped conversation and the status line settings into the target HOME. A first launch in that HOME can show a trust prompt. Accept it only for the directory the session already ran in.

Remove `--plan` to keep a plan executor open. If the initiating terminal will also issue step commands, run the executor as a background job in that same shell and keep it running. Refer to sessions using the returned anonymous tab references. Map those references through an approved local operator. Keep raw argv, paths, conversation IDs and rendered screen contents in the local verification environment.

Use `opena2a agy switch --plan-id <plan-id> --step status --json` for the current state and next steps. For `observe` session state, an authorized local operator checks the idle prompt, active turns and pending confirmations. A prompt with no active turn or pending confirmation can be idle alongside a background timer. The plan's initiating terminal or a registered rootorc records the current evidence with `--step check-idle --tab <tab-ref> --evidence idle|timer|stalled`. Wait for active turns to finish. Escalate a timeout, a changed binding or an unknown state to rootorc.

At checkpoint A, review the plan's target, scope, affected tabs, route changes and steps, including conditional import and rollback. Any rootorc with a verified Registry binding can run `opena2a agy switch --confirm <plan-id> --json` from its registered Orca coordinator terminal. One approval covers the whole plan.

If the plan has no rootorc approval, the executor asks Human “是否授权这次切换” after showing the plan. Record the UTC time when asking. Use `opena2a agy switch --confirm <plan-id> --approved-by human --asked-at <UTC_TIMESTAMP> --json` from the same verified local Orca terminal only after asking Human and receiving an explicit yes. Human can answer in plain language. The executor supplies the plan ID and sends the question time in `YYYY-MM-DDTHH:MM:SSZ` format. The private manifest records the terminal and question time. If `--asked-at` is omitted, the CLI records the confirmation time.

For D48 proxy approval, include `--operator-proxy` in the preview, the
foreground plan, and the Human confirmation command. Rootorc notifies Human
through Feishu before the first Human tab exits. Review the anonymous count
and preflight codes. `sessions_unmanaged` blocks the entire switch.
The read-only preview reports `menu_closable` when it recognizes a menu
that the tool can close. After approval, the executor can send one Esc to
that tab at the first check or before exit. It verifies that the normal
composer and status bar return with the exact same draft or empty composer
and no confirmation prompt. If verification fails, `menu_open` reports the
handle for Human review. `folded_paste`, `draft_unreadable`, and
`draft_input_unavailable` identify other tabs that need Human attention
before exit. `waiting_idle` means the executor is waiting for an idle TUI
with no queued input, running background
task, or confirmation. The executor rechecks the group and each tab. Human
handles pending confirmations.

For an immediate stop, run `opena2a agy switch --revoke <plan-id> --json` from a registered rootorc, the verified initiating terminal, or the terminal that recorded Human's approval. Stop forward actions when the plan is revoked. Check `status` before manual input, account work, or closing an isolated tab. If an external write was already submitted, verify its outcome before starting rollback. Recovery can still return to the original account and routes. A revoked, expired or changed plan requires fresh inventory and approval for another switch.

## Exit the original sessions

The active plan writes a private mapping and restore manifest under the OpenA2A data directory in `agy-switch/<plan-id>.json`. Use the mapping locally to identify the original tab and process before operating.

Use `exit` and `check-exit` in order for each tab. For a proxied tab or
eligible Dispatch, the executor saves the complete readable draft in memory
and sends SIGTERM once to the verified agy process. Keep the executor
running through recovery.

1. At checkpoint A, run `--step exit --tab <tab-ref>`. On `operator_exit`,
   have the tab's authorized operator confirm idle and preserve any draft
   privately before signalling the verified process. If the composer shows
   a folded paste, ask Human to preserve the original. Resolve incomplete
   drafts before signalling.
2. Run `--step check-exit --tab <tab-ref>`. Verify that the original process
   is gone, its shell has the foreground and one fresh resume hint names
   the planned conversation or another conversation stored in the same
   HOME. A conversation switched inside agy prints its own hint, and the
   plan then restores that conversation. Stop on `exit_review` or
   `exit_unknown` and hand the result to rootorc. Resolve outstanding exits
   before any account write.
3. If only some sessions exit, keep the original account. The proxy
   executor can recover verified exits on that account after the idle
   deadline. Use `status` to check recovery.
4. When `verify-original` reports `models_unavailable`, the original
   account cannot take the sessions back. Revoke the plan and start a new
   plan for the target. The exited tabs fall outside the new inventory.
   After the new plan verifies the target, resume each of them from the
   old manifest's directory, arguments and conversation. `finish` then
   reports `inventory_changed`, and the executor keeps observing until it
   exits.

## Account steps and rollback

With agy-auth 0.5.0, the executor identifies the current account by the
`data.current.id` in `agy-auth list --json` and requires one active registry
match. It checks the email case-insensitively against
`agy-auth current --json`, requires an unexpired credential and compares
the ID when supplied.

After checkpoint A and before the first exit, call `--step prepare`. The executor checks the isolated credential's identity, tool versions and available quota. After all exits are verified, use `--step import` when preparation reports `import_required`. The import leaves activation alone and checks that the registry set is unchanged.

For all-agy scope, run `--step routes` after verifying exits and before the switch. This applies the reviewed pause dates. Run `--step switch` followed by `--step verify`. With `switched_token_stale`, verification confirms the identity before `agy models` refreshes the credential and checks the identity and expiry again afterward. A `switch_unknown` receipt means inspect and verify the existing result. Use a new plan for another write attempt. A successful verification compares real credential identity, available models, remaining percentages and future reset times. If the command returns `quota_operator`, rootorc compares the current default-HOME agy and agy-auth readings privately and can report the match with `--evidence quota-matches`. Report only the outcome. On `usage_probe_failed`, pause and refer authentication or proxy recovery to rootorc.

Run `--step routes` again for all-agy scope after verifying the target or rolling back and before restoring tabs. This refreshes the agy cache and checks route eligibility and active identity. During the pause, review the primary and alternates for affected roles. Retry only the verification step after a failed refresh. A changed accounts file requires rootorc review before another config write.

Use the preapproved `--step rollback` after confirming all affected agy sessions have exited. It verifies the former account under the same identity and quota comparison rules. If the account and pause dates are still unchanged, use `--step verify-original` before recovering a partially exited batch. At checkpoint B, report the failed verification, rollback result and any changed acceptance criteria to rootorc before starting another plan.

## Recover and continue

Use `restore` and `check-restore` for each tab. The executor checks the
original shell prompt and output after exit. A supported right-side status,
such as a zsh exit code, can follow the prompt prefix. The executor sends
Ctrl+U alone, rereads the shell, then sends the resume command with Enter.
The executor pins the current PATH binary of any version for the resume.
On `restore_review`, have rootorc check the shell and binary. `shell_input_leak` identifies extra
shell output after the resume hint. Other tabs still receive a manual
restore receipt. A manual resume with the original binding and planned
arguments can be checked directly.
The updater can change the PATH binary while an old session continues on
its original executable. Wait on `child_process` for the updater.

The executor verifies the draft after refilling it without Enter. agy's
own soft wraps can become line breaks in the refilled draft. A `restore_pending` result allows another
readiness check. On `draft_restore_review`, use the returned handle and
keep the executor running. A later check reads the composer and activity
without resending the paste. The executor retains unverified drafts in
memory even if the plan times out or is revoked. Status lists held drafts by
tab reference and handle. While approval is active, run
`--step check-restore --tab <ref> --evidence draft-restored` to refill a
verified resume once. After revocation, use the same command to verify a
manual refill. Human tabs under proxy approval receive no continuation.

1. Use `--step restore --tab <tab-ref>` on each verified exit. For `operator_restore`, have the authorized operator reopen agy in the original tab and directory, using the private manifest's original arguments. Add `--conversation <id>` only if the original command lacked it. Pause for onboarding, trust, missing models or unknown history. If a model no longer exists, rootorc can coordinate a manual restart with a verified replacement and check the old history before deciding how to continue.
2. Check the expected original history and the current prompt. If a draft was held, refill it from the same private memory channel without Enter, verify it remains unsubmitted, and release the memory copy. For any tab that reported `draft` or `folded_paste` during exit, send `--step check-restore --tab <tab-ref> --evidence draft-restored`, including when Human handled the input locally and the composer is now empty. This blocks automated continuation. For other tabs with an empty composer, use `history-ready`, `history-unfinished`, or `history-timer` for verified unfinished work that also lost a timer.
3. For verified unfinished work on the target account, the coordinator of the original Dispatch's Run calls `--step continue --tab <tab-ref>` to attempt mail first. On `mail_coordinator_required`, hand this step to that Run's coordinator. If the runtime omits the composer state, the authorized operator can verify an empty composer and report `--evidence composer-empty`. Human-opened tabs and rootorc's terminal receive notification only.
4. For a definitive `mail_failed`, recheck the Dispatch and its empty composer. The command claims at most one terminal fallback for this switch and may submit it or return `terminal_operator` for the verified operator. With that receipt, recheck the current input and submit “继续” once. Include the instruction to recreate a timer if the plan recorded `history-timer`. Unknown delivery is a status check, not a second attempt. Confirm actual progress using `--step check-continue --tab <tab-ref> --evidence progress-observed` after observing the recovered turn.
5. For rollback after a partial restore, use `--step exit-restored` and `--step check-exit` for each restarted process before `--step rollback`. Use the same draft and protected-tab steps. Then restore on the verified former account.

Record remaining manual work and send `--step finish` once recovery is verified. This releases normal launch restrictions. Keep the foreground executor running through credential observation. An executor that stops before `finish` reports a `tool_failed` event with its final code to rootorc.

## Observe credentials

The executor samples after the switch or rollback, after recovery, and every five minutes until at least one hour has passed. Use `--step observe` to inspect or refresh the observation. `observing` means confirmation is pending. An interrupted executor or a missing sample reports `observation_missing`. If rootorc needs another switch urgently, use `--step stop-observation` to close the current watch with that incomplete status.

On `writeback`, notify rootorc using the plan ID, time and fixed status. The executor holds affected launches under the approved scope. Review the active identity and use the approved rollback or a new recovery plan if needed. After verifying the recovery, rootorc can run `opena2a agy switch --plan-id <plan-id> --step release-hold` for the plan that raised the hold. Use `--step status` to review archived receipts before taking further action.

For a runtime quota event, bind the plan with `--event-id <event-id>` when starting it. a2aops can read the same event's fixed receipt through `agy_switch_status` and ask Human for the plan decision when rootorc approval is absent. Record the decision and run the steps through the verified local Orca CLI.
