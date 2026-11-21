# P-session-relocate

Use the verified Claude Code and Orca versions in the playbook index. Start
with `opena2a session relocate --terminal <handle> --to <worktree> --dry-run`.
The preview finds the exact Claude process, document and destination. Both
launcher modes, `wrapped` and `direct`, use the first `claude` entry on the
source shell's PATH. The entry can resolve through up to 40 symlinks, and the
final target must be a regular file executable by the current user. Links,
their target and the directories traversed must be owned by the current user
or root. The directories and final file must deny write access to other users
via the other permission bit, with an exception for sticky directories.
A wrapped launcher must resolve to a different file from the inner Claude
binary. An unverifiable entry returns `launcher_unverified`.

Preview and plan status show `launcher_shared_write: true` for effective
group or ACL write access. The warning contains no paths or usernames. A busy,
ambiguous or unsupported session requires operator review.

Preview and status show `config_env` as `inherited` when the source Claude
process has no `CLAUDE_CONFIG_DIR`, or `explicit` when it sets the variable.
The plan privately records the source values of `HOME`, `CLAUDE_CONFIG_DIR`,
and `ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR`. Resume and manual recovery use the
original values and unset variables absent from the source process. In
particular, leave `CLAUDE_CONFIG_DIR` unset if the source left it unset, even
when the replacement shell sets it. Verify that the original values resolve
to the approved config root before starting Claude.

Run the same command without `--dry-run` to create the scoped approval plan.
Any verified Registry rootorc may run `opena2a session relocate --confirm
<plan-id>`. Without that approval, ask Human once from an Orca terminal.
After explicit consent, use the same terminal to confirm with
`--approved-by human --asked-at <UTC-time>`.

The plan covers backup, movement, native resume, verification, and recovery.
It pins the symlink chain and target file metadata. The resume helper
rechecks the approved entry against the replacement shell's PATH immediately
before launch and stops with `launcher_changed` if the check differs. Create
and approve a fresh plan if an older plan lacks the launcher pin or source
environment evidence.
After approval the executor may submit one guarded `/exit` to the identified
Registry Agent, including a registered rootorc. Run `--apply` from a separate
terminal. For an unregistered tab, `operator_exit_required` directs its
operator to exit Claude manually and leave the shell open. The a2aops service
may report this playbook for operator action.

After approval run `opena2a session relocate --apply <plan-id>`. Reissue it
after the exit finishes and the replacement reaches an idle prompt.
If the source coordinated a Run, invoke the same command from the verified
replacement terminal to move the Run and Registry binding before closing the
old tab. Check `opena2a session relocate --status <plan-id>` for the receipt.
Theme selection, login, workspace trust, or a missing conversation prompt in
the replacement tab stops the operation with `replacement_onboarding`.
Apply and status recommend rollback. Leave the replacement prompt untouched.

On failure use `opena2a session relocate --rollback <plan-id>`. If a binding
has already moved, restore its approved old destination using the live
coordinator and the existing Registry operator workflow before rolling files
back. Before restoring Claude from the original shell, recheck its PATH
launcher and compare it with the approved identity. If the launcher changed,
verify the current entry and obtain fresh approval for the manual restart.
Restore with the original session ID and startup options.
A lost create receipt needs operator reconciliation before repeating the
launch or moving the underlying files.
