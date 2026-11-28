# P-grok-switch

Tested with GrokSwitch 0.5.0 and Grok 1.0.89. The service gives advice.
Other versions are tried, not refused: each step checks its real result. Configuration changes and failed verification require rootorc review.

## Preconditions

Keep collection on `grok-switch list --json --offline`. This provides local
active-account evidence. Inactive accounts have unknown quota until an upstream
read-only endpoint is verified. Require tests for expiry, near expiry and 401
with zero exchange calls and zero credential writes.

Verify that GrokSwitch's file and per-account session locks also coordinate
timer, manual, ordinary process and isolated process refreshes. Test a timer
already running, a wake from sleep and concurrent requests using one fake
refresh token. A shared lock test must observe one exchange. The four-hour
timer uses jitter and catch-up. Its next-run timestamp is diagnostic.

## Procedure and verification

With both upstream checks verified, fresh remaining quota on a non-global
target, and approval for this operation, review
`grok-switch run <target> -- <original-task-arguments>`. Confirm the isolated
process is using the target and the global account stayed the same.

For a rootorc-maintained global change, use an approved maintenance window.
Record the timer's run state, pause it, let any previously triggered service
finish, and verify ordinary and isolated processes holding the affected
credentials have exited. Use `grok-switch switch <target> --offline` and
verify the active identity and a clean reopen. Restore the timer to its
recorded run state when the window ends, including after a failure.
After verifying the switch, run
`opena2a quota switch-complete --agent grok --account '<account>'`.

## Failure and rollback

Report an unknown result for rootorc review. If rollback is appropriate,
confirm the old account and use GrokSwitch under the same coordination.
When Grok reports `invalid_grant` or `reauthRequired`, ask Human to decide
on login. A previously saved snapshot cannot restore a rotated refresh token.
