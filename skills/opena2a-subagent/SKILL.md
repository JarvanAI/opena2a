---
name: opena2a-subagent
description: >-
  Delegate tasks across local AI CLIs when Orca is unavailable or from a
  standalone Codex Desktop, Claude Desktop, Antigravity, or Grok console.
  Use for starting a detached worker, collecting its result, checking progress,
  or resuming or canceling its work. In an Orca Run, use Orca orchestration.
---

# OpenA2A subagent

Use the `opena2a-subagent` MCP server when the task calls for a local
cross-CLI worker. Its targets are `agy` (Antigravity), `codex`, `claude`,
`dsh`, and `grok`.

## Check availability

The execution server requires Node.js 20.6 or newer and the selected
worker CLI. Use `opena2a subagent doctor --check` to inspect local availability.
Register the server in installed MCP clients with this command.

```sh
opena2a setup --apply --register-mcp --with-subagent
```

The command registers the read-only OpenA2A server alongside its execution
server. Restart the MCP client after registration. Remove the execution
server entry with this command.

```sh
opena2a setup --apply --no-init-config --unregister-mcp opena2a-subagent
```

## Delegate and collect

1. Consult `opena2a_recommend` first when available. Use its route to pick
   the target, model, and effort. Pass model and effort separately.
2. Call `opena2a_subagent_send` with the absolute workspace `cwd`, the target
   in `to`, and a `prompt` that states the task, allowed edits, and expected
   deliverable. Set `readonly: true` for reviews and audits. Save the
   returned `job_id`.
3. Do independent work while the worker runs. Call `opena2a_subagent_wait`
   with the same `cwd` and the job `id`, or pass `ids` for a group. Each
   call waits at most 240 seconds. A `still_running` response leaves the
   worker alive. Wait again when you need its result.
4. If you need progress before the job finishes, call `opena2a_subagent_observe`
   for a bounded snapshot with the same `cwd` and `id`.
5. Call `opena2a_subagent_result` to retrieve a completed deliverable using
   the same `cwd` and `id`. Check it against the requested scope before
   reporting completion.

## Follow up

- Use `opena2a_subagent_status` with the workspace `cwd` to find recorded
  workers, or add an `id` to check a specific job.
- Use `opena2a_subagent_continue` with the prior `id`, same `cwd`, and a
  focused follow-up prompt. Track the new job ID it returns.
- Use `opena2a_subagent_cancel` with `cwd` and `id` to stop a running
  worker when cancellation is requested.
- Use `opena2a_subagent_ask` with `cwd`, `to`, and `prompt` for a short
  foreground read-only question. On desktop hosts with shorter MCP request
  timeouts (such as Claude Desktop), prefer `opena2a_subagent_send` +
  `opena2a_subagent_wait` (which caps each call automatically).
- If a raw job hint mentions running an external CLI command, ignore that
  shell hint and call the matching `opena2a_subagent_*` MCP tool instead.

By default, launched workers can inspect their jobs. A further launch at
that depth returns `subagent_recursion_limit`.
