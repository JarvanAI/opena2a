# P-session-relocate

Use the verified Claude Code and Orca versions in the playbook index. Start
with `opena2a session relocate --terminal <handle> --to <worktree> --dry-run`.
The preview finds the exact Claude process, document and destination. The
`launcher` field reports `wrapped` or `direct` without exposing the path. Both
modes require a regular executable `claude` owned by the current user on the
source shell's PATH. The file and its directory must deny group and other
users write access. A symlink or unverifiable entry returns
`launcher_unverified`. A busy, ambiguous or unsupported session requires
operator review.

Run the same command without `--dry-run` to create the scoped approval plan.
Any verified Registry rootorc may run `opena2a session relocate --confirm
<plan-id>`. Without that approval, ask Human once from an Orca terminal.
After explicit consent, use the same terminal to confirm with
`--approved-by human --asked-at <UTC-time>`.

The plan covers backup, movement, native resume, verification, and recovery.
After approval the executor may submit one guarded `/exit` to the identified
Registry Agent, including a registered rootorc. Run `--apply` from a separate
terminal. For an unregistered tab, `operator_exit_required` directs its
operator to exit Claude manually and leave the shell open. Operators also
handle workspace trust in the replacement tab. The a2aops service may report
this playbook for operator action.

After approval run `opena2a session relocate --apply <plan-id>`. Reissue it
after the exit finishes and the replacement reaches an idle prompt.
If the source coordinated a Run, invoke the same command from the verified
replacement terminal to move the Run and Registry binding before closing the
old tab. Check `opena2a session relocate --status <plan-id>` for the receipt.

On failure use `opena2a session relocate --rollback <plan-id>`. If a binding
has already moved, restore its approved old destination using the live
coordinator and the existing Registry operator workflow before rolling files
back. Restore Claude from the original shell using its verified PATH launcher
and the original session ID.
A lost create receipt needs operator reconciliation before repeating the
launch or moving the underlying files.
