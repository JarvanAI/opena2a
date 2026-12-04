# P-codex-switch

Codex quota recovery is direct on quota exhaustion under Human standing
authorization. It was verified with codex-auth 0.13.4 (tested range 0.11.1–0.13.4),
Codex CLI 0.169.1–0.174.0 and Orca 1.4.263. Other versions are tried, not refused: each step checks its real result. A changed configuration shape
or a failed verification requires rootorc review.

## Preconditions

Use a fresh, attributable quota-stop signal for the pool used by the original
model. Escalate when `credits.has_credits` is true or unknown. Verify the target
account supports the original model and has fresh capacity in all applicable
windows. Record the previous account as a configured placeholder and identify
any stopped sessions from structured Orca evidence.

## Switch operation

1. Do **not** block on or wait to drain other open interactive Codex sessions.
   `codex-auth switch <profile>` (0.13.4) acquires `auth.lock`, saves live
   `auth.json` back to its profile snapshot, and swaps `auth.json` plus the
   active profile marker without killing running Codex processes or interrupting
   an in-flight turn (running turns finish cleanly and subsequent turns pick up
   the new auth).
2. Resolve the target placeholder privately and run
   `codex-auth switch <profile>` directly once a compatible target account has
   fresh capacity.
3. Verify that fresh `codex-auth` cache agrees on the new active identity (and
   confirm `plan_type` in the next turn or resumed session; profiles sharing a
   plan must be distinguished by active identity). Request fresh quota with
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
identity and delivery state before repeating a step. If rollback is
appropriate, switch back to the former verified profile with
`codex-auth switch <previous-profile>` and recheck identity and plan. Report a
failed or uncertain rollback to rootorc.

Automatic daemon-side unattended switching remains disabled for this release;
rootorc and authorized operators may run `codex-auth switch <profile>` directly
upon Codex quota exhaustion without asking for per-switch confirmation or
waiting for unrelated Codex windows to become idle.
