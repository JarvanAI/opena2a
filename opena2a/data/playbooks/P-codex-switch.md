# P-codex-switch

Codex quota recovery is advisory. It was tested with codex-auth 0.11.1,
Codex CLI 0.169.1 and Orca 1.4.263. Other versions are tried, not refused: each step checks its real result. A changed configuration shape
or a failed verification requires rootorc review.

## Preconditions

Use a fresh, attributable quota-stop signal for the pool used by the original
model. Escalate when `credits.has_credits` is true or unknown. Verify the target
account supports the original model and has fresh capacity in all applicable
windows. Record the previous account as a configured placeholder and identify
the affected sessions from structured Orca evidence.

## Manual operation

1. Check Orca worker and terminal states and confirm all relevant Codex
   sessions are idle. Recheck the full set immediately before switching.
   A new, busy, waiting or unknown session requires another review.
2. rootorc resolves the target placeholder privately and runs
   `codex-auth switch <profile>`. The documented command restarts the shared
   Codex app-server daemon. Its built-in all-session idle wait is unverified.
3. Check that the daemon answers and that fresh codex-auth cache and Orca
   rate-limit evidence agree on the new active identity. Verify `plan_type`
   in a fresh test turn or the resumed session. Profiles sharing a plan must
   be distinguished by active identity. Request fresh quota with
   `opena2a quota switch-complete --agent codex --account '<account>'`.
4. For an affected live Dispatch worker, check `git status` if the stopped
   turn may have modified files. Send “继续” once by Orca mail to the original
   interactive Run. Retain the original request nonce when replaying mail
   with reliable evidence of non-delivery. Check that the worker resumed
   progress after mail acceptance.

An explicit mail failure can be reviewed for the D24 terminal exception.
Require a verified switch, the same live Dispatch and process, and an empty,
submittable composer with no pending confirmation. Record the claim before the
single attempt for the event. Notify the operator of Human tabs and rootorc
terminals. Refer exited `codex exec` work to rootorc for redispatch review.
An unknown receipt, changed binding, draft or pending confirmation requires
manual review.

## Failure and rollback

Record the last verified step. After an interruption, recheck the active
identity, daemon and delivery state before repeating a step. If rollback is
appropriate, rootorc rechecks the full idle census, switches to the former
verified profile with the same command, and checks identity, daemon and plan
again. Report a failed or uncertain rollback to rootorc.

Live acceptance remains pending for restart behavior with running sessions,
switch and rollback, actual mail wake-up, D24 continuation, and the scope of
Orca `account select`. Automatic switching remains disabled for this release.
