# P-safeguard-fallback

Handle an Anthropic safeguard refusal on **Claude 5.6** models only (`opus` 5.6 and `sonnet` 5.6).

## Scope

- Applies **strictly** to Claude **5.6** runs (`claude/opus`, `claude/sonnet`, or explicit `claude-opus-5-6*` / `claude-sonnet-5-6*` models).
- Does **not** apply to non-5.6 Claude versions (`<= 5.5`) or other model vendors (`openai`, `google`, `xai`, `deepseek`).
- For LLM pretraining or biomedicine tasks, avoid Claude proactively via `--domain pretraining` / `--domain biomed` (or `--exclude-vendor anthropic`) instead of relying on runtime fallback.

## Procedure

1. **Confirm refusal & close the failed 5.6 dispatch**
   - Verify the failed run used a Claude 5.6 model (`opus` 5.6 or `sonnet` 5.6) and was rejected by Anthropic safeguard rather than a CLI/network/quota error.
   - Record the refused dispatch as failed:
     ```sh
     opena2a report --phase finish --dispatch-id '<dispatch-id>' --status failed
     ```

2. **Downgrade once to Opus 5.5 and retry**
   - Retry **once** with **Opus 5.5** using the exact same task spec (both Opus 5.6 and Sonnet 5.6 downgrade to Opus 5.5).
   - Do **not** obfuscate, reword, or disguise the prompt to evade safety checks.
   - Preferred downgrade target on Claude Code (same Claude Pro pool): `claude/claude-opus-5-5` at matching effort (or `high` if no exact effort applies):
     ```sh
     opena2a dispatch --role <role> --task <task> \
       --deviate --agent claude --model claude-opus-5-5 --effort <effort> --reason safeguard_fallback \
       -- --worktree current --spec-file '<task-file>'
     ```
   - Alternative downgrade target when Claude Pro quota is unavailable and Antigravity Ultra is available: `antigravity/claude-opus-5-5` (`claude-opus-5-5-high`).

3. **If Opus 5.5 also refuses or fails, stop and notify the Human**
   - Record the retry dispatch as failed:
     ```sh
     opena2a report --phase finish --dispatch-id '<retry-dispatch-id>' --status failed
     ```
   - **Accept this lane as failed** — do **not** retry a second time or silently circumvent the refusal.
   - Notify the Human clearly with:
     - the task / seat affected,
     - the original Claude 5.6 model that hit safeguard,
     - the Opus 5.5 downgrade target that also refused or failed,
     - and whether other independent lanes (if any) succeeded.
