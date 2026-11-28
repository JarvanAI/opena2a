# P-agyw-launch

Tested on Linux with agyw 0.3.0, agy 1.5.13 or 1.5.14, and Orca 1.4.263.
Other versions are tried, not refused: each step checks its real result. Verify the private account mapping before starting. A changed
mapping format or failed verification needs rootorc review.

## Preflight

Confirm whether the request covers the default HOME or all agy work.
Switching the default HOME leaves existing agyw sessions on their isolated
accounts. P3 can still recommend any eligible isolated account with an
`agyw_profile`. If Human requests a single account for all agy work, obtain
approval for a future `paused_until` date on the other accounts, and have
the operators close or migrate those isolated sessions. Keep their profile
and tracking settings so P3 can resume using them on the date. Use the preflight in
`P-agy-global-switch` to identify sessions by process HOME, parent chain and
Orca tab, and to obtain rootorc's approval before any exit.

## Procedure

### Bootstrap the isolated HOME

Open one temporary terminal for the intended account and target worktree.
Let Human complete login and choose the theme, service terms and data-use
settings. Data collection is initially selected. Have Human confirm it.
Confirm directory trust in the target directory. A different directory
requires its own trust decision. Close the temporary terminal after setup.
agyw keeps `settings.json` per profile, so this bootstrap leaves the HOME
without the default HOME's `statusLine` and `title`. The launch copies any
missing one, and the daemon does the same for every tracked profile HOME
that agy has started in, however it was started. agy reads them only at
start, so restart a running session to show the status line. With
`--conversation <id>`, it resumes that conversation. When the profile's HOME
lacks it, the launch copies the conversation, annotations and brain from the
one other agy HOME that holds it. The original stays in place. A running
process with that conversation stops the launch with
`launch_conversation_busy`.

### Start and dispatch the worker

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

### Support a default-HOME switch

If `agy-auth` reports `forbidden` for its saved target snapshot, check that
the target isolated HOME is usable. Follow the approved `agy-auth import
<isolated-credential-path>` step in `P-agy-global-switch`. Omit `--activate`
and compare the before and after account count and set.

For any isolated session that needs to close or migrate, confirm the
operator, wait for idle, and preserve readable drafts in memory. An idle
agent timer may outlive Orca's wait for idle. Record it so the operator
can ask the agent to re-create it after restart. Ask Human to save or
submit folded pastes before exit. For a stale banner marker, the approved
operator follows the guarded two-step `/exit` procedure in
`P-agy-global-switch`. An existing conversation moves only through a
rootorc-approved handoff. The live same-tab recovery evidence applies to
account switches within the default HOME.

## Verification

Check Orca recognizes the new terminal as an agy worker, work begins, and
the process uses the intended isolated account. Verify that the creation command
and exposed terminal metadata contain the account placeholder and public model
arguments. Verify that the default HOME still uses its original account.
The local profile enters argv only at the launcher-to-agyw boundary. Check
Orca process metadata in the live acceptance before enabling the procedure.

After an all-agy switch, refresh quota and inspect the P3 primary and
alternate agy recommendations. Confirm that only the target account can
be routed and that isolated sessions using other accounts are closed or
migrated. For default-HOME account validation use credential identity and
same-period remaining percentages, with both reset times in the future,
as described in `P-agy-global-switch`.

The P3 launcher rechecks the pause date and any scoped launch hold when
starting an isolated worker. If it reports `launch_agy_writeback_review`,
have rootorc verify the switch outcome and clear the hold before dispatch.

## Failure and rollback

Verify the dispatch outcome before repeating a launch. Close only the
terminals from this attempt that have yet to make work progress. Preserve
the isolated profile and its history. For existing conversations moving
between profiles, have rootorc hand the task off and record the new dispatch.
After a failed all-agy switch, follow the default-HOME rollback in
`P-agy-global-switch`. Restore the approved entries' prior `paused_until`
values or their absence, then refresh quota and verify routing. Have
the operators recover any affected isolated sessions on their former
accounts, check their context, restore readable drafts without submitting
them, and request continuation only for unfinished work under D24.
