# P-agy-global-switch

The release uses Plan B. The review range for the global procedure is
agy-auth 0.5.0, agyw 0.3.0, agy 1.5.13 and Orca 1.4.263. Unknown versions
or configuration changes require review of the global path.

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

## Plan A — global procedure under review

Use the global procedure only after all JAR-51 checks below pass and the
operation receives case-specific approval. Account HOME must be attributable.
With `account_home_unknown`, only session-scoped handling is available.

Before switching, confirm quota in every needed target pool. Save a private
0600 restore manifest with each default-HOME tab's worktree, original launch
arguments, conversation ID and prior activity. Verify all are idle, recheck
the set and fence new launches. Busy or unknown status, a changed list, a
draft or pending confirmation stops the procedure.

Recheck the tab and process before a permitted `/exit`. Human and rootorc
terminals require their operators. Keep the tabs open. If any old process
remains, restore the exited sessions on the existing account and escalate.
Only after every old process exits may the approved operator run
`agy-auth switch --target cli <account>`.

Verify the new identity with `agy-auth current` and model availability with
`agy models`. Restore the original command in each original tab with its
`--conversation <id>`. Verify context and progress for each tab. For
unfinished, verified Dispatches, apply the D24 continuation rules. Preserve
failed restores in the private manifest and refer them to rootorc. An unknown
switch outcome requires identity verification before any retry.

To roll back after a verified switch, apply the same idle, exit, identity
and recovery checks before switching back to the verified former account.
Observe identity and credential write times for at least one hour after the
switch or rollback.

## JAR-51 evidence before enabling global recovery

All five checks remain pending. Use only two approved test accounts in a
temporary agyw HOME and explicitly approved disposable Orca tabs. Before a
test, verify file fallback, keyring isolation, symlinks and environment
overrides. Every resolved credential path must stay inside the isolated
environment. Report only timestamps and test account placeholders.

| Check | Operations that need approval | Acceptance evidence |
| --- | --- | --- |
| Experiment 1 — old-process refresh | Test-account refresh and possible credential write; a disposable tab if required | Compare credential modification times and anonymized identities before and after refresh. Determine whether an old process writes back the former account. |
| Experiment 2 — cross-project restore | Switch test accounts in the same isolated HOME, write isolated credentials and start a temporary session | Switch between two different project IDs and use `--conversation <id>`. Verify whether the target account restores the original context. |
| Experiment 3 — idle and reopen | Create disposable Orca tabs and enter or arrange a controlled exit and reopen | Record which structured Orca states prove idle. Reopen in the same tab and verify the original arguments, conversation and worker identity. |
| Experiment 4 — busy and partial recovery | Create test tabs, start an active turn and exercise exit and recovery actions | Observe waiting, timeout and escalation. Verify drafts, pending confirmation and unknown state cannot proceed. Restore only tabs already exited after a partial failure. |
| One-hour observation | Perform a test switch and the approved recovery steps before observing isolated credential timestamps and identity | Confirm at least two previously working tabs recovered their original context and the old identity did not write back during the hour after the switch. |

rootorc will arrange the live checks after merge and inform Human before
testing. Until they pass, global recovery remains under review. Use the
isolated worker launch for new work.
