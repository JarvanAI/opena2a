# Document directory protocol

Keep documentation that should travel with the repository in `docs/` and commit it to product Git. Use the existing directories by purpose.

- `docs/planning/` holds roadmaps and plans shared across tasks.
- `docs/rfcs/` holds proposals and design decisions.
- `docs/contracts/` holds current behavior, interfaces, and compatibility guarantees.
- `docs/runbooks/` holds repeatable operational procedures.
- `docs/verification/` holds shared test plans and results that future contributors need.

Keep working material for a single task in the gitignored `.docs/<task>/` directory in the current worktree. Choose a stable task name such as `jar-57`. Place the task spec, notes, and evidence directly inside it. Add `acceptance.md` when explicit checks help and `exec-plan.md` when the task needs a written execution plan. Run the repository's own checks and keep task-specific output in that local directory.

When a task changes a lasting contract, decision, or procedure, update the relevant shared document in `docs/` as part of the product change. `.docs/` is reserved for local task material. This layout supersedes all prior paths and tooling.

See the original protocol for historical context. [Arborist-Orca upstream documentation](https://github.com/JasonJarvan/Arborist-Orca/tree/main/docs)
