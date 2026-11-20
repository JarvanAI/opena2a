# P-agyw-launch

Linux review range: agyw 0.3.0, agy 1.5.13 and Orca 1.4.263. Verify the
combination and the private account mapping before starting. An unknown
version, changed mapping format or failed verification needs rootorc review.

## Bootstrap the isolated HOME

Open one temporary terminal for the intended account and target worktree.
Let Human complete login and choose the theme, service terms and data-use
settings. Data collection is initially selected. Have Human confirm it.
Confirm directory trust in the target directory. A different directory
requires its own trust decision. Close the temporary terminal after setup.

## Start and dispatch the worker

1. Use the two-stage worker launch from `opena2a recommend`. The fresh work
   terminal starts `opena2a agy-launch --account <account> --model <model>`.
   The local process resolves the profile from the private account file and
   executes `agyw exec <profile> --dangerously-skip-permissions --model <model>`.
   The model arguments can also carry a supported `--effort` value.
2. Confirm the isolated account, model and ready state in the new terminal.
   An incomplete bootstrap or trust prompt requires Human review. The
   bootstrap terminal's scrollback can trigger `agent_prompt_blocked`.
3. Record the start and dispatch using
   `orchestration worker-start --terminal <handle> --spec-file <spec-file>`.
   The terminal argument supplies the already started model.

## Verification

Check Orca recognizes the new terminal as an agy worker, work begins, and
the process uses the intended isolated account. Verify that the creation command
and exposed terminal metadata contain the account placeholder and public model
arguments. Verify that the default HOME still uses its original account.
The local profile enters argv only at the launcher-to-agyw boundary. Check
Orca process metadata in the live acceptance before enabling the procedure.

## Failure and rollback

Verify the dispatch outcome before repeating a launch. Close only the
terminals from this attempt that have yet to make work progress. Preserve
the isolated profile and its history. For existing conversations moving
between profiles, have rootorc hand the task off and record the new dispatch.
