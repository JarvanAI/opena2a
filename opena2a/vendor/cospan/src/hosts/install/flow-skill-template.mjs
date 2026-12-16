import { BUILTIN_CONFIG } from '../../runtime/targets/config.mjs';
import { stripAgyEffortSuffix } from '../../runtime/drivers/agy-protocol.mjs';
import { cliCommandPrefix, COSPAN_BIN_PATH } from '../../runtime/targets/package-bin.mjs';

const agyBaseModel = (shortcut) =>
  stripAgyEffortSuffix(BUILTIN_CONFIG.mappings.agy[shortcut] || shortcut);
const AGY_NEON_MODEL = agyBaseModel('neon');
const CODEX_SOL_MODEL = BUILTIN_CONFIG.mappings.codex.sol || BUILTIN_CONFIG.defaults.codex.model;
const CLAUDE_SONNET_MODEL = agyBaseModel('sonnet');
const GROK_BUILD_MODEL = BUILTIN_CONFIG.mappings.grok?.build || 'grok-4.7';

const FLOW_EXAMPLE_SNIPPET = [
  '```js',
  "import { agent, refine } from 'cospan/flow';",
  '',
  '// Prefer globally unique `<harness>/<exact-model-id>` identifiers for version determinism:',
  `const coderAgent = agent('agy/${AGY_NEON_MODEL}', {`,
  "  effort: 'high',",
  "  instructions: 'Follow AGENTS.md and run targeted checks before finishing.',",
  '});',
  `const codeReviewer = agent('codex/${CODEX_SOL_MODEL}', { effort: 'high', readonly: true });`,
  `const diffSimplifier = agent('agy/${AGY_NEON_MODEL}', { effort: 'high', readonly: true });`,
  '',
  'export default async ({ prompt: issuePrompt, cwd, trace }) => {',
  "  let coderSession = await coderAgent.run(issuePrompt, { stage: 'dev' });",
  '  const unresolvedBlockers = [];',
  '  const simplificationNotes = [];',
  '',
  '  coderSession = await refine(coderSession, {',
  '    evaluator: codeReviewer,',
  "    criteria: 'Follow REVIEW.md.',",
  '    maxRounds: 2,',
  "    stage: 'review',",
  '  });',
  '  if (coderSession.blocked) return coderSession; // halt only on true P0 blockers',
  '  if (!coderSession.passed) {',
  '    unresolvedBlockers.push(coderSession.feedback || coderSession.summary);',
  '  }',
  '',
  '  coderSession = await refine(coderSession, {',
  '    evaluator: diffSimplifier,',
  "    criteria: 'Follow SIMPLIFY.md.',",
  '    maxRounds: 1,',
  "    stage: 'simplify',",
  '  });',
  '  if (coderSession.blocked) return coderSession;',
  '  if (!coderSession.passed) {',
  '    simplificationNotes.push(coderSession.feedback || coderSession.summary);',
  '  }',
  '',
  '  const blockerSuffix = unresolvedBlockers.length',
  '    ? `\\n\\n## Unresolved Review Blockers (Requires Human/Host Sign-Off — Do Not Auto-Merge)' +
    "\\n- ${unresolvedBlockers.join('\\n- ')}`",
  "    : '';",
  '  const simplifySuffix = simplificationNotes.length',
  '    ? `\\n\\n## Optional Simplification Notes (non-blocking)' +
    "\\n- ${simplificationNotes.join('\\n- ')}`",
  "    : '';",
  '  const openPrPrompt =',
  '    `Run verification checks and open the PR.${blockerSuffix}${simplifySuffix}`;',
  "  const publishedSession = await coderSession.continue(openPrPrompt, { stage: 'pr' });",
  '  // Best-effort post-step: attach trace.upsertIn(prBody) via JS/gh after `pr` finishes',
  '  return publishedSession;',
  '};',
  '```',
].join('\n');

const CORE_FLOW_PRINCIPLES =
  `## Core Flow Principles\n\n` +
  `1. **Default to \`<workspace>/.cospan/flows/<name>/\` when authoring flows**: Save any ` +
  `workflow that references repo docs, verification gates, or branch conventions ` +
  `(\`AGENTS.md\`, \`REVIEW.md\`, \`SIMPLIFY.md\`, test commands) inside ` +
  `\`<workspace>/.cospan/flows/<name>/flow.mjs\` so it stays version-controlled and shared ` +
  `with the repo (workspace flows automatically shadow same-named global flows). Reserve ` +
  `\`~/.cospan/flows/<name>/\` strictly for personal, repo-agnostic utilities.\n` +
  `2. **Keep \`.mjs\` pure orchestration & never wrap repo docs**: Reference repo-native ` +
  `guides directly via path pointers (\`Follow AGENTS.md\`, \`Follow REVIEW.md\`, ` +
  `\`Follow SIMPLIFY.md\`)—never restate them into duplicate wrapper \`.md\` files. Only ` +
  `colocate a \`.md\` file alongside \`flow.mjs\` for genuinely flow-specific prompt text ` +
  `and import it via \`import taskPrompt from './task.md'\` (\`.md\` and \`.txt\` resolve ` +
  `to UTF-8 strings natively).\n` +
  `3. **Progressive disclosure over prompt stuffing**: Pass compact L0 pointers/manifests ` +
  `(issue ID, \`baseHead\`, changed/untracked file list, \`diff --stat\`) and let agents ` +
  `fetch diffs and files via commands on demand instead of pasting raw diffs or full ` +
  `manuals.\n` +
  `4. **Closed session pipelines**: Chain \`let coderSession = await coderAgent.run(...); ` +
  `coderSession = await refine(coderSession, ...); ` +
  `return await coderSession.continue(...)\` directly with zero wrapper unwrapping.\n` +
  `5. **Occam's Razor on primitives**: Use plain JS \`await\` / \`if\` / \`Promise.all\` ` +
  `for simple chaining, branching, and fan-out; reach for \`synthesize\`, \`orchestrate\`, ` +
  `or \`refine\` only when blind deliberation, dynamic fan-out, or stateful ` +
  `evaluation-optimization loops add real value.\n` +
  `6. **Progress-first resilience — never downgrade unresolved review blockers**: Reserve ` +
  `early aborts for \`session.blocked\` (true P0 hazards: broken invariants, security/data-loss ` +
  `risk, or missing human decision). When a correctness \`review\` loop exhausts \`maxRounds\` ` +
  `with real \`revise\` blockers still open, keep the deliverable moving but surface them ` +
  `prominently as **Unresolved Review Blockers requiring human/host sign-off**—never relabel ` +
  `them as \`non-blocking\`. Reserve non-blocking \`FYI\` downgrades strictly for optional ` +
  `polish passes such as \`simplify\` (capped at \`maxRounds: 1\`).\n` +
  `7. **Parallelize independent work; chain dependent passes**: Fan out genuinely ` +
  `independent read-only lenses (via \`Promise.all\` or \`synthesize\`, e.g. a standalone ` +
  `multi-lens review report) and partition parallel writers by core conflict domain ` +
  `instead of serializing unrelated work. Keep dependent review-fix passes (e.g. ` +
  `correctness \`review\` -> post-fix \`simplify\`) cleanly chained with native ` +
  `\`refine()\` instead of hand-rolling custom JS evaluators around LLM agents.\n` +
  `8. **Verify locally before external side effects**: Run fast targeted checks during ` +
  `iteration, then complete full gates and isolated interactive/smoke verification ` +
  `*before* preview deployments, PR publication, or external notifications so defects ` +
  `are caught before triggering repeated build-and-deploy cycles.\n` +
  `9. **Keep machine facts out of LLM copy-paste**: Prefer deterministic tool/JS ground ` +
  `truth over asking LLMs to transcribe structured payloads or regex-parsing their ` +
  `prose—\`refine()\` builds L0 git manifests automatically, and post-step telemetry ` +
  `(such as attaching \`trace.toMarkdown()\` / \`trace.upsertIn(body)\` to a PR/MR via ` +
  `\`gh pr edit\`) should run in best-effort JS (\`try/catch\`) *after* the publishing ` +
  `turn finishes so the timeline is complete, verbatim, and never fails delivery.\n` +
  `10. **Self-evident, unabbreviated names in \`.mjs\`**: Since \`.mjs\` has no static type ` +
  `annotations, avoid abbreviations or vague names (\`work\`, \`task\`, \`note\`, \`res\`) ` +
  `in the core loop—name agents by role (\`coderAgent\`, \`codeReviewer\`, ` +
  `\`diffSimplifier\`), resumable handles \`...Session\` (\`coderSession\`), model inputs ` +
  `\`...Prompt\` / \`...Instructions\` (\`issuePrompt\`, \`openPrPrompt\`), and intermediate ` +
  `data by full domain nouns (\`unresolvedBlockers\`).\n\n`;

function renderPrimitivesBody() {
  return (
    `## Four Orthogonal Primitives ` +
    `(\`import { agent, synthesize, orchestrate, refine } from 'cospan/flow'\`)\n\n` +
    `Mapped directly to Anthropic's effective agent workflow patterns:\n\n` +
    `1. **\`agent('<harness>/<model-id>', options)\` (Chaining / Routing / Parallelism)**: ` +
    `Stateless preset using globally unique \`<harness>/<exact-model-id>\` (e.g. ` +
    `\`codex/${CODEX_SOL_MODEL}\`, \`agy/${AGY_NEON_MODEL}\`, ` +
    `\`claude/${CLAUDE_SONNET_MODEL}\`, ` +
    `\`dsh/<provider>/<model>\`, \`grok/${GROK_BUILD_MODEL}\`), with optional \`{ effort, ` +
    `readonly, timeout, cwd, ` +
    `instructions, description, schema, role }\`. Compose with plain JS \`await\`, \`if\`, ` +
    `\`Promise.all\`, and \`session.touches(globs)\`. Calling \`await coderAgent.run(prompt, ` +
    `turnOpts?)\` (optionally passing \`{ cwd }\` for worktree-isolated parallelism) returns a ` +
    `resumable \`Session\` (\`{ text, data, resumable, cwd, baseHead, touchedFiles, ` +
    `touches(globs), diff, turnDiff, continue(nextPrompt, turnOpts?) }\`).\n` +
    `2. **\`synthesize(prompt, { agents, synthesizer, stage? })\` ` +
    `(Blind Parallel Analysis & Synthesis)**: Runs \`agents\` independently in parallel under ` +
    `\`readonly: true\`, then synthesizes consensus and trade-offs via \`synthesizer\`.\n` +
    `3. **\`orchestrate(prompt, { lead, workers, isolation?, stage? })\` ` +
    `(Dynamic Orchestrator-Workers)**: Pass \`workers: { explorer: explorerAgent, ` +
    `coder: coderAgent }\` (or \`{ agent, description }\` entries to populate the lead's ` +
    `Worker Selection Table); \`lead\` dynamically spawns \`0..N\` parallel workers via ` +
    `\`cospan flow spawn\` and collects batches via \`cospan wait <id1> <id2> ...\`, ` +
    `returning \`lead\`'s resumable \`Session\` (\`leadSession\`) so subsequent \`refine()\` ` +
    `or \`.continue()\` talks directly to \`lead\` while retaining access to the worker ` +
    `roster. \`isolation\` (\`"auto"\` default | \`"shared"\` | \`"worktree"\`) is a ` +
    `prompt-level coordination suggestion injected into \`lead\` (not runtime-enforced).\n` +
    `4. **\`refine(session, { evaluator, criteria?, maxRounds = 2, stage? })\` ` +
    `(General \`Session -> Session\` Evaluator-Optimizer)**: Accepts any \`Session\` handle ` +
    `(\`agent.run\`, \`orchestrate\`, or prior \`refine\`) and returns a chainable \`Session\` ` +
    `with \`.passed\`, \`.blocked\`, \`.verdict\` (\`'pass' | 'revise' | 'blocked'\`), ` +
    `\`.rounds\` (fix cycles executed, \`0..=maxRounds\`), \`.summary\`, \`.feedback\`, and ` +
    `\`.evaluations\`. \`evaluator\` accepts an \`agent(...)\` preset (\`readonly: true\`, ` +
    `L0 git workspace pointer with \`baseHead\` and evaluator session reuse via \`.continue()\`) ` +
    `or a JS function \`(session, { round, stage, criteria }) => { pass, summary?, feedback? }\` ` +
    `for deterministic shell/test checks. Set \`maxRounds: 0\` for one-shot ` +
    `evaluation without rework.\n\n` +
    CORE_FLOW_PRINCIPLES +
    `## Chainable Example (\`.cospan/flows/dev/flow.mjs\`)\n\n` +
    `${FLOW_EXAMPLE_SNIPPET}\n`
  );
}

const FLOW_STORAGE_NOTE =
  'Run saved flows — workspace-first (`<workspace>/.cospan/flows/<name>/flow.mjs`, ' +
  'default for repo workflows and shadowing global `~/.cospan/flows/<name>/flow.mjs`, ' +
  'or single-file `<name>.mjs`) — or pass an explicit `.mjs` file / flow directory path';

export function renderAgyFlowSkill({
  cospanBin = COSPAN_BIN_PATH,
  platform = process.platform,
} = {}) {
  const cmd = cliCommandPrefix(cospanBin);
  const useInlineWait = platform === 'win32';
  const desc =
    'Programmable cross-harness workflows (`cospan-flow`). ' +
    'Orchestrate `agy`, `codex`, `claude`, `dsh`, and `grok` with `agent`, `synthesize`, ' +
    '`orchestrate`, and `refine` primitives out-of-process without bloating host context.';
  const launchSection = useInlineWait
    ? `## Launch & Collect (Windows Single-Command, Zero Polling)\n\n` +
      `- List presets: \`${cmd} flow list\`\n` +
      `- Start & collect in one command (\`WaitMsBeforeAsync: 500\`, then end turn): ` +
      `\`${cmd} flow <name-or-path> --wait --prompt "<prompt>"\` (keeps the flow worker alive ` +
      `inside Antigravity's Windows Job Object and exits with the report + bottleneck footer; ` +
      `never split \`flow\` and \`wait\` across separate \`run_command\` calls on Windows)\n` +
      `- Peek or cancel tree: \`${cmd} observe <flow-id>\` / \`${cmd} cancel <flow-id>\`\n` +
      `- Stage profile & PR diagram: \`${cmd} flow trace [<flow-id>] [--markdown|--json]\`\n\n`
    : `## Launch & Collect (Detached, Zero Polling)\n\n` +
      `- List presets: \`${cmd} flow list\`\n` +
      `- Start detached flow: \`${cmd} flow <name-or-path> --prompt "<prompt>"\` ` +
      `(prints \`Flow flow-xxxx started\`)\n` +
      `- Collect using background \`wait\` (\`WaitMsBeforeAsync: 500\`), then end turn: ` +
      `\`${cmd} wait <flow-id> --timeout 60m\` (or pass \`--wait\` on \`flow\` to submit and ` +
      `wait in one command)\n` +
      `- Peek or cancel tree: \`${cmd} observe <flow-id>\` / ` +
      `\`${cmd} cancel <flow-id>\`\n` +
      `- Stage profile & PR diagram: \`${cmd} flow trace [<flow-id>] [--markdown|--json]\` ` +
      `(every completed flow also appends a bottleneck profile footer automatically)\n\n`;
  return (
    `---\nname: cospan-flow\ndescription: ${desc}\n---\n\n` +
    `# cospan-flow — Cross-Harness Programmable Workflows\n\n` +
    `${FLOW_STORAGE_NOTE} for multi-step orchestration.\n\n` +
    launchSection +
    renderPrimitivesBody()
  );
}

export function renderCodexFlowSkill({ cospanBin = COSPAN_BIN_PATH } = {}) {
  const cmd = cliCommandPrefix(cospanBin);
  const desc =
    'Programmable cross-harness workflows via cospan (`cospan_flow` MCP ' +
    'or `cospan flow` CLI) using `agent`, `synthesize`, `orchestrate`, and `refine` primitives.';
  return (
    `---\nname: flow\ndescription: ${desc}\n---\n\n` +
    `# $cospan:flow — Cross-Harness Programmable Workflows\n\n` +
    `${FLOW_STORAGE_NOTE} via \`cospan_flow\` (preferred) or CLI:\n\n` +
    `- **MCP**: \`cospan_flow({ cwd, flow: "<name-or-path>", prompt: "<prompt>" })\` -> ` +
    `\`cospan_wait({ cwd, id: "<flow-id>", timeout: "30m" })\`\n` +
    `- **CLI fallback**: \`${cmd} flow <name-or-path> --prompt "<prompt>"\` -> ` +
    `\`${cmd} wait <flow-id> --timeout 30m\` (profile: \`${cmd} flow trace [<flow-id>] ` +
    `[--markdown|--json]\`)\n\n` +
    renderPrimitivesBody()
  );
}
