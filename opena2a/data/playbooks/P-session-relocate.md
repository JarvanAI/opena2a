# P-session-relocate

Use the verified Claude Code and Orca versions in the playbook index. Start
with `opena2a session relocate --terminal <handle> --to <worktree> --dry-run`.
The preview finds the exact Claude process, document and destination. A busy,
ambiguous or unsupported session requires operator review.

Run the same command without `--dry-run` to create the scoped approval plan.
Any verified Registry rootorc may run `opena2a session relocate --confirm
<plan-id>`. Without that approval, ask Human once from an Orca terminal.
After explicit consent, use the same terminal to confirm with
`--approved-by human --asked-at <UTC-time>`.

The plan covers backup, one guarded `/exit` of the identified Agent only,
movement, native resume, verification, and recovery. D24 applies to other
terminal traffic. Operators handle workspace trust in the replacement tab.
The a2aops service may report this playbook for operator action.
