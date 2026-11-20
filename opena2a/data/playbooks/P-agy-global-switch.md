# P-agy-global-switch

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
