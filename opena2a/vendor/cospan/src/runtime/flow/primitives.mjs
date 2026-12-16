import fs from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { DEFAULT_SEND_TIMEOUT, durationToMs, parseValidSendTimeout } from '../jobs/contract.mjs';
import { getDriver } from '../drivers/index.mjs';
import { cliCommandPrefix, resolveCospanBinPath } from '../targets/package-bin.mjs';
import { workspaceStateDir } from '../jobs/store.mjs';
import { excerpt } from '../observation.mjs';
import { processIdentity } from '../jobs/process-tree.mjs';
import { collectGitManifest } from './git-delta.mjs';
import {
  assertFlowAdmissionOpen,
  ensureFlowContext,
  publishFlowStage,
  requireNonEmptyPrompt,
  runAgentTurn,
} from './runtime.mjs';
import { validateSchemaDefinition } from './schema.mjs';
import { createStageGroupId, recordTraceStep } from './trace.mjs';
import { evalStageName, fixStageName } from './trace-render.mjs';

const WORKER_NAME_RE = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$/u;
const ROSTER_ID_CHARS = 8;
const PROPOSAL_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
const REFINABLE_SESSION_KINDS = new Set(['agent', 'orchestrate', 'refine']);
const VALID_VERDICTS = new Set(['pass', 'revise', 'blocked']);
const MAX_AUTHOR_SUMMARY_BYTES = 4 * 1024;
const MAX_FALLBACK_SUMMARY_BYTES = 160;
const ERROR_PREVIEW_CHARS = 120;

// Prompt-level coordination suggestions injected into `orchestrate()` lead (not runtime-enforced).
const ISOLATION_PROMPT_SUGGESTIONS = {
  auto:
    'Suggested workspace policy (auto — prompt guidance): Default to dispatching workers ' +
    'directly in the current workspace for read-only tasks, sequential tasks, or parallel ' +
    'edits touching disjoint files/directories (instruct workers not to run git ' +
    'commit/checkout/reset). Only create temporary `git worktree` directories when parallel ' +
    'writable workers must modify overlapping files or run conflicting full-repo builds; if ' +
    'you create worktrees, merge verified changes back into the current branch and run ' +
    '`git worktree remove` before finishing.',
  shared:
    'Suggested workspace policy (shared — prompt guidance): Run all workers directly in the ' +
    'current workspace directory. Partition file ownership across workers to avoid edit ' +
    'collisions and avoid creating git worktrees.',
  worktree:
    'Suggested workspace policy (worktree — prompt guidance): Isolate each parallel writable ' +
    'worker in its own temporary `git worktree`, verify its changes, merge them back into ' +
    'the current branch, and remove temporary worktrees before finishing.',
};

const REFINE_VERDICT_SCHEMA = {
  type: 'object',
  required: ['verdict', 'summary'],
  properties: {
    verdict: { type: 'string', enum: ['pass', 'revise', 'blocked'] },
    summary: { type: 'string' },
    feedback: { type: 'string' },
  },
};

export function isAgentPreset(candidate) {
  return typeof candidate === 'function' && candidate.isCospanAgent === true;
}

// --- 1. agent() ---

function parseAgentSpec(spec, options) {
  if (typeof spec !== 'string' || !spec.trim()) {
    throw new Error('agent(spec, options) requires `<harness>/<model-id>` or `<harness>`.');
  }
  const raw = spec.trim();
  const slashIdx = raw.indexOf('/');
  if (slashIdx === -1) return { target: raw, model: options.model };

  const target = raw.slice(0, slashIdx).trim();
  const specModel = raw.slice(slashIdx + 1).trim();
  if (!specModel) {
    throw new Error(`Invalid agent spec "${raw}": expected "<harness>/<model-id>".`);
  }
  if (options.model !== undefined && options.model !== specModel) {
    throw new Error(`Conflicting model in agent("${raw}") vs options.model ("${options.model}").`);
  }
  return { target, model: specModel };
}

export function agent(spec, options = {}) {
  if (!options || typeof options !== 'object' || Array.isArray(options)) {
    throw new Error('agent(spec, options) expects an options object.');
  }
  const { target, model } = parseAgentSpec(spec, options);
  const driver = getDriver(target);
  const validatedTimeout =
    options.timeout !== undefined && options.timeout !== null
      ? parseValidSendTimeout(options.timeout)
      : undefined;
  const schema = options.schema !== undefined ? options.schema : null;
  validateSchemaDefinition(schema);
  const preset = (prompt, callOpts = {}) => runAgentTurn(preset, prompt, callOpts);
  Object.defineProperties(preset, {
    isCospanAgent: { value: true, enumerable: true },
    run: { value: preset, enumerable: true },
    target: { value: driver.id, enumerable: true },
    model: { value: model, enumerable: true },
    effort: { value: options.effort, enumerable: true },
    readonly: { value: Boolean(options.readonly), enumerable: true },
    timeout: { value: validatedTimeout, enumerable: true },
    cwd: { value: options.cwd || null, enumerable: true },
    instructions: { value: options.instructions || '', enumerable: true },
    description: {
      value: options.description ? String(options.description).trim() : '',
      enumerable: true,
    },
    schema: { value: schema, enumerable: true },
    role: { value: options.role || null, enumerable: true },
  });
  return Object.freeze(preset);
}

// --- 2. synthesize() ---

function validateSynthesizeInputs(prompt, opts) {
  requireNonEmptyPrompt(prompt, 'synthesize(prompt, options) prompt');
  if (!opts || typeof opts !== 'object' || Array.isArray(opts)) {
    throw new Error('synthesize(prompt, options) expects an options object.');
  }
  const { agents, synthesizer } = opts;
  if (!Array.isArray(agents) || agents.length === 0) {
    throw new Error('synthesize() requires a non-empty `agents` array of agent(...) presets.');
  }
  if (!agents.every(isAgentPreset)) {
    throw new Error('synthesize() `agents` only accepts agent(...) presets.');
  }
  if (!isAgentPreset(synthesizer)) {
    throw new Error('synthesize() requires a `synthesizer` agent(...) preset.');
  }
}

function buildSynthesisPrompt(prompt, proposals) {
  const blocks = proposals.map((p, idx) => {
    const letter = PROPOSAL_ALPHABET[idx % PROPOSAL_ALPHABET.length];
    const label = idx >= PROPOSAL_ALPHABET.length ? `${letter}${idx}` : letter;
    return `### Proposal ${label}\n${p.text}`;
  });
  return (
    `You are synthesizing ${proposals.length} independent blind analyses for the task below.\n` +
    `Align genuine consensus, surface concrete trade-offs or disagreements without papering ` +
    `over them, and produce a clear, actionable synthesis.\n\n` +
    `## Original Prompt\n${prompt.trim()}\n\n` +
    `## Blind Proposals\n\n${blocks.join('\n\n---\n\n')}`
  );
}

export async function synthesize(prompt, opts = {}) {
  validateSynthesizeInputs(prompt, opts);
  const { agents, synthesizer, stage = 'synthesize' } = opts;
  const groupId = createStageGroupId(stage);
  const ctx = ensureFlowContext();
  publishFlowStage(ctx, { phase: stage, stepLabel: `${stage}:analyze`, status: 'running' });

  const groupAbort = new AbortController();
  let firstErr = null;
  const settled = await Promise.allSettled(
    agents.map((member, i) =>
      runAgentTurn(member, prompt, {
        readonly: true,
        schema: null,
        stage,
        groupId,
        role: member.role || `analyst-${i + 1}`,
        signal: groupAbort.signal,
      }).catch((err) => {
        if (!firstErr) firstErr = err;
        groupAbort.abort();
        throw err;
      })
    )
  );
  if (firstErr) throw firstErr;
  const proposals = settled.map((s) => s.value);

  const synthPrompt = buildSynthesisPrompt(prompt, proposals);
  const synthTurn = await runAgentTurn(synthesizer, synthPrompt, {
    readonly: true,
    stage,
    groupId,
    role: 'synthesizer',
  });
  return {
    kind: 'synthesize',
    text: synthTurn.text,
    data: synthTurn.data,
    proposals,
    synthesizer: synthTurn,
  };
}

// --- 3. orchestrate() ---

function buildWorkerRosterSpec(name, rawDef) {
  if (!WORKER_NAME_RE.test(name)) {
    throw new Error(`Invalid orchestrate worker name "${name}".`);
  }
  const preset = isAgentPreset(rawDef) ? rawDef : rawDef?.agent;
  if (!isAgentPreset(preset)) {
    throw new Error(
      `orchestrate() worker "${name}" must be an agent(...) preset or { agent, description }.`
    );
  }
  if (preset.schema) {
    throw new Error(
      `orchestrate() worker "${name}" cannot set \`schema\`; validate structured output on lead.`
    );
  }
  const inlineDesc = !isAgentPreset(rawDef) && rawDef.description ? String(rawDef.description) : '';
  return {
    name,
    target: preset.target,
    model: preset.model ?? null,
    effort: preset.effort ?? null,
    readonly: Boolean(preset.readonly),
    timeout: preset.timeout || null,
    instructions: preset.instructions || '',
    description: (inlineDesc || preset.description || preset.role || '').trim(),
  };
}

function normalizeOrchestrateWorkers(workers) {
  if (!workers || typeof workers !== 'object' || Array.isArray(workers)) {
    throw new Error(
      'orchestrate() requires `workers: { <name>: agent(...) | { agent, description } }`.'
    );
  }
  const entries = Object.entries(workers);
  if (entries.length === 0) throw new Error('orchestrate() `workers` cannot be empty.');
  const map = {};
  for (const [name, val] of entries) map[name] = buildWorkerRosterSpec(name, val);
  return map;
}

function formatTableCell(text) {
  return String(text || '-')
    .replace(/\s+/gu, ' ')
    .replace(/\|/gu, '\\|')
    .trim();
}

function resolveOrchestrateWaitTimeout(workerMap) {
  let best = null;
  let bestMs = 0;
  for (const w of Object.values(workerMap)) {
    const effective = w.timeout || DEFAULT_SEND_TIMEOUT;
    const ms = durationToMs(effective);
    if (Number.isFinite(ms) && ms > bestMs) {
      bestMs = ms;
      best = effective;
    }
  }
  return best || DEFAULT_SEND_TIMEOUT;
}

function buildOrchestrateLeadPrompt(prompt, workerMap, isolation) {
  const cmd = cliCommandPrefix(resolveCospanBinPath());
  const waitTimeout = resolveOrchestrateWaitTimeout(workerMap);
  const rows = Object.values(workerMap).map((w) => {
    const mode = w.readonly ? 'readonly' : 'writable';
    const modelTag = w.model ? `${w.target}/${w.model}` : w.target;
    const suitedFor = formatTableCell(w.description || 'General subtask execution');
    return `| \`${w.name}\` | \`${modelTag}\` | ${mode} | ${suitedFor} |`;
  });
  return (
    `[cospan-flow orchestrate]\n` +
    `You are the lead orchestrator. Inspect the codebase and task first, dynamically decide ` +
    `how many subtasks are warranted (do not over-split trivial work; fan out N parallel ` +
    `workers when genuinely independent), verify integrated results, and summarize.\n\n` +
    `## Worker Selection Table (each template may be spawned 0..N times concurrently)\n` +
    `| Worker | Model | Access | Best suited for |\n` +
    `| --- | --- | --- | --- |\n` +
    `${rows.join('\n')}\n\n` +
    `## Dispatch & Batch Collection Commands\n` +
    `- Spawn a worker instance (prefer \`--prompt-file <path>\` for multi-line subtask specs, ` +
    `or \`--prompt "<short>"\`): ` +
    `\`${cmd} flow spawn <worker-name> --prompt "<subtask>"\` (prints \`job_id\` immediately)\n` +
    `- Collect 1 or many parallel workers in ONE call: ` +
    `\`${cmd} wait <job-id-1> [<job-id-2> ...] --timeout ${waitTimeout}\`\n` +
    `- Continue a worker session: \`${cmd} continue --id <job-id> --prompt "<delta>"\`\n\n` +
    `## Coordination Suggestions\n` +
    `- ${ISOLATION_PROMPT_SUGGESTIONS[isolation]}\n\n` +
    `## Stage Task\n${prompt.trim()}`
  );
}

export async function orchestrate(prompt, opts = {}) {
  requireNonEmptyPrompt(prompt, 'orchestrate(prompt, options) prompt');
  if (!opts || typeof opts !== 'object' || Array.isArray(opts)) {
    throw new Error('orchestrate(prompt, options) expects an options object.');
  }
  const { lead, workers, isolation = 'auto', stage = 'orchestrate' } = opts;
  if (!isAgentPreset(lead)) {
    throw new Error('orchestrate() requires a `lead` agent(...) preset.');
  }
  if (!Object.hasOwn(ISOLATION_PROMPT_SUGGESTIONS, isolation)) {
    throw new Error(
      `Invalid orchestrate isolation "${isolation}" (expected auto|shared|worktree).`
    );
  }
  const workerMap = normalizeOrchestrateWorkers(workers);
  const ctx = ensureFlowContext();
  assertFlowAdmissionOpen(ctx);
  const jobsDir = path.join(workspaceStateDir(ctx.root), 'jobs');
  const prefix = ctx.flowId || 'flow-adhoc';
  const rosterFile = path.join(
    jobsDir,
    `${prefix}-${randomUUID().slice(0, ROSTER_ID_CHARS)}.roster.json`
  );
  const ownerPid = ctx.ownerPid ?? process.pid;
  const ownerIdentity = ctx.ownerIdentity ?? processIdentity(ownerPid);
  fs.writeFileSync(
    rosterFile,
    JSON.stringify(
      {
        flow_id: ctx.flowId,
        repo_root: ctx.root,
        stage,
        isolation,
        permissions: ctx.permissions || null,
        explicit_config_path: ctx.configPath || null,
        owner_pid: ownerPid,
        owner_identity: ownerIdentity,
        workers: workerMap,
      },
      null,
      2
    ) + '\n'
  );
  ctx.rosterFiles?.add(rosterFile);

  const leadPrompt = buildOrchestrateLeadPrompt(prompt, workerMap, isolation);
  const rosterEnv = { COSPAN_FLOW_ROSTER: rosterFile };
  return runAgentTurn(lead, leadPrompt, {
    stage,
    groupId: createStageGroupId(stage),
    role: 'lead',
    resultKind: 'orchestrate',
    stickyEnv: rosterEnv,
  });
}

// --- 4. refine() ---

function validateRefineInputs(session, evaluator, maxRounds) {
  if (!session || typeof session !== 'object') {
    throw new Error('refine(session, options) requires a Session handle.');
  }
  if (session.kind === 'synthesize') {
    throw new Error(
      'refine() requires a Session handle from agent.run(), orchestrate(), or refine(), ' +
        'not a synthesize() result.'
    );
  }
  if (!REFINABLE_SESSION_KINDS.has(session.kind) || typeof session.continue !== 'function') {
    throw new Error(
      'refine() requires the Session returned by awaiting agent.run(), orchestrate(), or refine().'
    );
  }
  if (typeof evaluator === 'string') {
    throw new Error(
      'refine() expected an agent(...) preset or function for `evaluator`, not a string ' +
        '(pass static rules via `agent(..., { instructions })` or `criteria`).'
    );
  }
  if (!isAgentPreset(evaluator) && typeof evaluator !== 'function') {
    throw new Error('refine() requires `evaluator` to be an agent(...) preset or JS function.');
  }
  if (!Number.isInteger(maxRounds) || maxRounds < 0) {
    throw new Error('refine() `maxRounds` must be a non-negative integer (`>= 0`).');
  }
  if (maxRounds > 0 && !session.sessionId) {
    throw new Error(
      `refine() with maxRounds=${maxRounds} requires a resumable Session (missing sessionId); ` +
        `use maxRounds: 0 for one-shot evaluation.`
    );
  }
}

function normalizeEvalVerdict(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new Error(
      'refine() evaluator must return { pass, summary?, feedback? } or ' +
        '{ verdict, summary?, feedback? }.'
    );
  }
  let verdict;
  if (typeof raw.verdict === 'string') {
    if (!VALID_VERDICTS.has(raw.verdict)) {
      throw new Error(`refine() evaluator returned invalid verdict "${raw.verdict}".`);
    }
    verdict = raw.verdict;
  } else if (typeof raw.pass === 'boolean') {
    verdict = raw.pass ? 'pass' : 'revise';
  } else {
    throw new Error(
      'refine() evaluator must include boolean `pass` or `verdict` ("pass"|"revise"|"blocked").'
    );
  }
  const feedback = typeof raw.feedback === 'string' ? raw.feedback.trim() : '';
  const explicitSummary = typeof raw.summary === 'string' ? raw.summary.trim() : '';
  const firstLine = feedback
    ? excerpt(feedback.split(/\r?\n/u)[0], MAX_FALLBACK_SUMMARY_BYTES).text
    : '';
  const fallback =
    verdict === 'pass'
      ? 'Passed'
      : firstLine || (verdict === 'blocked' ? 'Blocked' : 'Revision requested');
  return { verdict, summary: explicitSummary || fallback, feedback };
}

function renderManifestSection(session, manifest, workCwd, isConfirm) {
  const baseHead = manifest.baseHead || session.baseHead || null;
  const diffRef = baseHead || 'HEAD';
  const statusLines =
    manifest.statusShort ||
    (session.touchedFiles?.length
      ? session.touchedFiles.map((f) => `M ${f}`).join('\n')
      : '(none)');
  const statSection = manifest.diffStat ? `\n\n### Diff Stat\n${manifest.diffStat}` : '';
  const authorText = excerpt(session.text || '', MAX_AUTHOR_SUMMARY_BYTES).text || '(empty)';
  const heading = isConfirm
    ? '## Workspace Status (L0 Manifest)'
    : '## Progressive Inspection (L0 Manifest)';
  const reportTitle = isConfirm ? '## Author Fix Report' : '## Author Summary';
  return (
    `${heading}\n` +
    `- Workspace: ${workCwd}\n` +
    `- Base Commit: ${baseHead || '(none)'}\n\n` +
    `### Touched / Status\n${statusLines}${statSection}\n\n` +
    `Inspect actual changes on demand rather than guessing from summaries:\n` +
    `- Tracked diffs: \`git diff ${diffRef} -- <file>\`\n` +
    `- Untracked / new files: read the file directly from the workspace\n\n` +
    `${reportTitle}\n${authorText}`
  );
}

function buildLlmEvalPrompt({
  session,
  manifest,
  workCwd,
  criteria,
  round,
  maxRounds,
  canResumeEval,
  priorEval,
}) {
  const cleanCriteria = String(criteria || '').trim();
  const criteriaBlock = cleanCriteria ? `\n\n## Criteria\n${cleanCriteria}` : '';
  const isConfirm = round > 0;
  let header;
  if (!isConfirm) {
    header =
      `[Refine Evaluation — Initial Check (up to ${maxRounds} fix round(s) available)]\n` +
      `Evaluate the work below against the criteria.\n` +
      `Return \`verdict: "pass"\` if ready, \`"revise"\` with concise actionable \`feedback\` ` +
      `if concrete defects remain, or \`"blocked"\` ONLY for true P0 blockers (broken core ` +
      `invariant, security/data-loss hazard, or missing human decision/credentials) that must ` +
      `halt the pipeline.${criteriaBlock}`;
  } else {
    const priorBlock = !canResumeEval
      ? `${criteriaBlock}\n\n## Prior Findings\n${priorEval.feedback || priorEval.summary}`
      : '';
    header =
      `[Refine Evaluation — Confirmation Check ${round}/${maxRounds}]\n` +
      `Verify whether prior findings were resolved without introducing regressions.\n` +
      `Return \`"pass"\`, \`"revise"\` (only for remaining or new concrete issues), ` +
      `or \`"blocked"\` (true P0 blockers only).${priorBlock}`;
  }

  const hasFiles = manifest.files.length > 0 || (session.touchedFiles?.length ?? 0) > 0;
  if (!hasFiles) {
    const label = isConfirm ? '## Revised Deliverable' : '## Deliverable';
    return `${header}\n\n${label}\n${session.text || '(empty)'}`;
  }
  return `${header}\n\n${renderManifestSection(session, manifest, workCwd, isConfirm)}`;
}

async function runLlmEvaluation(params) {
  const { evaluator, evalState, round, stage, groupId, workCwd, originBaseline } = params;
  const canResumeEval = round > 0 && Boolean(evalState.turn?.sessionId);
  const manifest = collectGitManifest(workCwd, originBaseline);
  const prompt = buildLlmEvalPrompt({ ...params, manifest, canResumeEval });
  const turnOpts = {
    cwd: workCwd,
    readonly: true,
    schema: REFINE_VERDICT_SCHEMA,
    stage: evalStageName(stage, round),
    groupId,
    role: 'evaluator',
  };
  const nextTurn = canResumeEval
    ? await evalState.turn.continue(prompt, turnOpts)
    : await runAgentTurn(evaluator, prompt, turnOpts);
  evalState.turn = nextTurn;
  return {
    round,
    ...normalizeEvalVerdict(nextTurn.data),
    ...(nextTurn.jobId ? { jobId: nextTurn.jobId } : {}),
  };
}

async function runJsEvaluation({ evaluator, session, round, stage, groupId, criteria }) {
  const ctx = ensureFlowContext();
  assertFlowAdmissionOpen(ctx);
  const evalStage = evalStageName(stage, round);
  const stepLabel = `${evalStage}:evaluator`;
  publishFlowStage(ctx, { phase: evalStage, stepLabel, status: 'running' });
  const startedAt = new Date().toISOString();
  const t0 = Date.now();
  let normalized;
  try {
    normalized = normalizeEvalVerdict(await evaluator(session, { round, stage, criteria }));
  } catch (err) {
    recordTraceStep(ctx, {
      stage: evalStage,
      groupId,
      role: 'evaluator',
      target: 'js',
      model: 'fn',
      status: 'error',
      startedAt,
      finishedAt: new Date().toISOString(),
      durationMs: Date.now() - t0,
      summary: excerpt(err.message || 'JS evaluator failed', ERROR_PREVIEW_CHARS).text,
    });
    throw err;
  }
  recordTraceStep(ctx, {
    stage: evalStage,
    groupId,
    role: 'evaluator',
    target: 'js',
    model: 'fn',
    startedAt,
    finishedAt: new Date().toISOString(),
    durationMs: Date.now() - t0,
    verdict: normalized.verdict,
    summary: normalized.summary,
  });
  publishFlowStage(ctx, {
    phase: evalStage,
    stepLabel,
    status: 'done',
    text: `${normalized.verdict}: ${normalized.summary}`,
  });
  return { round, ...normalized };
}

function buildRefineResult(finalSession, finalEval, rounds, evaluations) {
  return {
    ...finalSession,
    kind: 'refine',
    passed: finalEval.verdict === 'pass',
    blocked: finalEval.verdict === 'blocked',
    verdict: finalEval.verdict,
    rounds,
    summary: finalEval.summary,
    feedback: finalEval.feedback,
    evaluations,
  };
}

export async function refine(session, opts = {}) {
  if (!opts || typeof opts !== 'object' || Array.isArray(opts)) {
    throw new Error('refine(session, options) expects an options object as the second argument.');
  }
  const { evaluator, criteria = '', maxRounds = 2, stage = 'refine' } = opts;
  validateRefineInputs(session, evaluator, maxRounds);

  let currentSession = session;
  const groupId = createStageGroupId(stage);
  const workCwd = currentSession.cwd || ensureFlowContext().cwd;
  const isLlm = isAgentPreset(evaluator);
  const evalState = { turn: null };
  const evaluations = [];
  const originBaseline = currentSession.baseBaseline || {
    head: currentSession.baseHead,
    statusMap: null,
  };

  const runEval = (round, priorEval) =>
    (isLlm ? runLlmEvaluation : runJsEvaluation)({
      evaluator,
      session: currentSession,
      evalState,
      round,
      maxRounds,
      criteria,
      stage,
      groupId,
      workCwd,
      originBaseline,
      priorEval,
    });

  let lastEval = await runEval(0, null);
  evaluations.push(lastEval);
  if (lastEval.verdict === 'pass' || lastEval.verdict === 'blocked' || maxRounds === 0) {
    return buildRefineResult(currentSession, lastEval, 0, evaluations);
  }

  for (let round = 1; round <= maxRounds; round++) {
    const reworkPrompt =
      `[Refine Round ${round}/${maxRounds} — Revision Requested]\n` +
      `Summary: ${lastEval.summary}\n\n` +
      `Address the following evaluation feedback, verify locally, and report what changed:\n` +
      `${lastEval.feedback || lastEval.summary}`;
    currentSession = await currentSession.continue(reworkPrompt, {
      stage: fixStageName(stage, round),
      groupId,
    });
    lastEval = await runEval(round, lastEval);
    evaluations.push(lastEval);
    if (lastEval.verdict === 'pass' || lastEval.verdict === 'blocked') {
      return buildRefineResult(currentSession, lastEval, round, evaluations);
    }
  }
  return buildRefineResult(currentSession, lastEval, maxRounds, evaluations);
}
