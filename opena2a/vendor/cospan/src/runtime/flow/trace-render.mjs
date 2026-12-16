import { excerpt } from '../observation.mjs';

const AGY_EFFORT_SUFFIX_RE = /-(?:low|medium|high|xhigh|max)$/iu;

const FIX_STAGE_RE = /:fix\d+$/u;
const EVAL_STAGE_RE = /:eval\d+$/u;
const SECOND_BOTTLENECK_MIN_PCT = 15;
const DEFAULT_CELL_MAX_CHARS = 120;
const OUTCOME_MAX_CHARS = 140;
const STAGE_CELL_MAX_CHARS = 48;
const MODEL_CELL_MAX_CHARS = 36;
export const TRACE_START_MARKER = '<!-- cospan-flow-trace:start -->';
export const TRACE_END_MARKER = '<!-- cospan-flow-trace:end -->';
const escapeRegex = (s) => s.replace(/[.*+?^${}()|[\]\\]/gu, '\\$&');
const TRACE_BLOCK_RE = new RegExp(
  `${escapeRegex(TRACE_START_MARKER)}[\\s\\S]*?${escapeRegex(TRACE_END_MARKER)}`,
  'u'
);

export function evalStageName(stage, round) {
  return `${stage}:eval${round}`;
}

export function fixStageName(stage, round) {
  return `${stage}:fix${round}`;
}

export function isEvalStage(stage, role = null) {
  return role === 'evaluator' || EVAL_STAGE_RE.test(String(stage || ''));
}

export function isFixStage(stage) {
  return FIX_STAGE_RE.test(String(stage || ''));
}

export function formatDuration(rawMs) {
  const ms = Math.max(0, Math.round(Number(rawMs) || 0));
  if (ms < 1000) return `${ms}ms`;
  const totalSec = Math.round(ms / 1000);
  if (totalSec < 60) return `${totalSec}s`;
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  if (mins < 60) return `${mins}m ${String(secs).padStart(2, '0')}s`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  return `${hrs}h ${String(remMins).padStart(2, '0')}m`;
}

export function shortModelLabel(model, target, effort = null) {
  const raw = String(model || '').trim();
  if (!raw) return String(target || 'agent');
  if (target !== 'agy') return raw;
  const stripped = raw.replace(AGY_EFFORT_SUFFIX_RE, '');
  if (stripped && stripped !== raw) return stripped;
  if (effort) {
    const suffix = `-${String(effort).toLowerCase()}`;
    if (raw.toLowerCase().endsWith(suffix) && raw.length > suffix.length) {
      return raw.slice(0, -suffix.length);
    }
  }
  return raw;
}

export function stageGroupName(stage) {
  const raw = String(stage || 'step').trim();
  const idx = raw.indexOf(':');
  return idx === -1 ? raw : raw.slice(0, idx);
}

export function parseIsoMs(iso) {
  if (!iso) return NaN;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : NaN;
}

function cleanCell(text, maxLen = DEFAULT_CELL_MAX_CHARS) {
  const single = String(text || '')
    .replace(/\s+/gu, ' ')
    .replace(/\|/gu, '\\|')
    .trim();
  if (!single) return '';
  const { text: clipped, truncated } = excerpt(single, maxLen);
  return truncated ? `${clipped.trimEnd()}…` : clipped;
}

function escapeMermaid(text) {
  return String(text || '')
    .replace(/[\r\n]+/gu, ' ')
    .replace(/"/gu, "'")
    .trim();
}

function spanDurationMs(items, fallbackSum) {
  let minStart = Infinity;
  let maxEnd = -Infinity;
  for (const item of items) {
    const s = parseIsoMs(item.startedAt);
    const e = parseIsoMs(item.finishedAt);
    if (Number.isFinite(s) && Number.isFinite(e) && e >= s) {
      minStart = Math.min(minStart, s);
      maxEnd = Math.max(maxEnd, e);
    }
  }
  return maxEnd >= minStart && Number.isFinite(minStart) ? maxEnd - minStart : fallbackSum;
}

function computeStepDurationMs(raw) {
  if (typeof raw.durationMs === 'number' && Number.isFinite(raw.durationMs)) {
    return Math.max(0, Math.round(raw.durationMs));
  }
  const startMs = parseIsoMs(raw.startedAt);
  const endMs = parseIsoMs(raw.finishedAt);
  if (Number.isFinite(startMs) && Number.isFinite(endMs) && endMs >= startMs) {
    return Math.round(endMs - startMs);
  }
  return 0;
}

export function normalizeStep(raw) {
  const stage = String(raw.stage || 'step');
  return {
    stage,
    group: stageGroupName(stage),
    groupId: raw.groupId ? String(raw.groupId) : null,
    role: raw.role || null,
    target: raw.target || null,
    model: raw.model || null,
    effort: raw.effort || null,
    jobId: raw.jobId || null,
    status: raw.status || 'done',
    startedAt: raw.startedAt || null,
    finishedAt: raw.finishedAt || null,
    durationMs: computeStepDurationMs(raw),
    verdict: raw.verdict || null,
    summary: raw.summary ? String(raw.summary).trim() : '',
  };
}

function buildGroupStats(name, steps) {
  const sumMs = steps.reduce((acc, s) => acc + s.durationMs, 0);
  const durationMs = spanDurationMs(steps, sumMs);
  const models = [];
  let fixRounds = 0;
  let fixMs = 0;
  let evalCount = 0;
  let evalMs = 0;
  let finalVerdict = null;
  let failed = false;

  for (const step of steps) {
    const label = shortModelLabel(step.model, step.target, step.effort);
    if (!models.includes(label)) models.push(label);
    if (isFixStage(step.stage)) {
      fixRounds += 1;
      fixMs += step.durationMs;
    } else if (isEvalStage(step.stage, step.role)) {
      evalCount += 1;
      evalMs += step.durationMs;
    }
    if (step.verdict) finalVerdict = step.verdict;
    if (step.status && step.status !== 'done') failed = true;
  }

  return {
    name,
    steps,
    stepCount: steps.length,
    durationMs,
    sharePct: 0,
    models,
    fixRounds,
    fixMs,
    evalCount,
    evalMs,
    finalVerdict,
    failed,
  };
}

function groupContiguousSteps(steps) {
  const buckets = [];
  const byGroupId = new Map();
  for (const step of steps) {
    if (step.groupId) {
      const existing = byGroupId.get(step.groupId);
      if (existing) {
        existing.steps.push(step);
      } else {
        const bucket = { key: step.groupId, explicit: true, name: step.group, steps: [step] };
        byGroupId.set(step.groupId, bucket);
        buckets.push(bucket);
      }
      continue;
    }
    const prev = buckets.at(-1);
    if (prev && !prev.explicit && prev.key === step.group) prev.steps.push(step);
    else buckets.push({ key: step.group, explicit: false, name: step.group, steps: [step] });
  }
  return buckets.map((b) => buildGroupStats(b.name, b.steps));
}

function buildConclusion(groups, stepCount, totalFixes) {
  if (!groups.length) return 'No recorded flow steps.';
  const [top, second = null] = [...groups].sort((a, b) => b.durationMs - a.durationMs);
  const topSpan = `${formatDuration(top.durationMs)} (${top.sharePct}%)`;
  let line = `**${top.name}** was the top bottleneck at **${topSpan}**`;
  if (top.fixRounds > 0) {
    const unit = top.fixRounds === 1 ? 'round' : 'rounds';
    line +=
      ` (${top.fixRounds} fix ${unit}: ${formatDuration(top.fixMs)} fixing, ` +
      `${formatDuration(top.evalMs)} evaluating)`;
  }
  if (second && second.sharePct >= SECOND_BOTTLENECK_MIN_PCT) {
    const secSpan = `${formatDuration(second.durationMs)} (${second.sharePct}%)`;
    line += `, followed by **${second.name}** at **${secSpan}**`;
  }
  const stepUnit = stepCount === 1 ? 'step' : 'steps';
  const loopNote =
    totalFixes > 0 ? `, ${totalFixes} fix ${totalFixes === 1 ? 'loop' : 'loops'}` : '';
  line += `. Total: ${stepCount} ${stepUnit}${loopNote}.`;

  const flagged = groups.filter(
    (g) => g.finalVerdict === 'blocked' || g.finalVerdict === 'revise' || g.failed
  );
  if (flagged.length) {
    const tags = flagged.map(
      (g) => `${g.name} (${g.finalVerdict ? g.finalVerdict.toUpperCase() : 'FAILED'})`
    );
    line += ` Flagged: ${tags.join(', ')}.`;
  }
  return line;
}

export function summarizeTrace(traceData) {
  const steps = (traceData?.steps || []).map(normalizeStep);
  const groups = groupContiguousSteps(steps);
  const groupSum = groups.reduce((acc, g) => acc + g.durationMs, 0);
  const flowStart = parseIsoMs(traceData?.startedAt);
  const flowEnd = parseIsoMs(traceData?.finishedAt);
  const wallFlow =
    Number.isFinite(flowStart) && Number.isFinite(flowEnd) && flowEnd >= flowStart
      ? flowEnd - flowStart
      : 0;
  const totalMs = wallFlow > 0 ? wallFlow : spanDurationMs(steps, groupSum);
  for (const g of groups) {
    g.sharePct = totalMs > 0 ? Math.round((g.durationMs / totalMs) * 100) : 0;
  }
  const totalFixes = groups.reduce((acc, g) => acc + g.fixRounds, 0);
  return {
    totalMs,
    stepCount: steps.length,
    totalFixes,
    groups,
    steps,
    conclusion: buildConclusion(groups, steps.length, totalFixes),
  };
}

function formatStepOutcome(step) {
  const note = cleanCell(step.summary, OUTCOME_MAX_CHARS);
  if (step.verdict) {
    const tag = `\`${step.verdict.toUpperCase()}\``;
    return !note || note.toLowerCase() === 'passed' ? tag : `${tag} — ${note}`;
  }
  if (step.status !== 'done') {
    const tag = `\`${step.status.toUpperCase()}\``;
    return note ? `${tag} — ${note}` : tag;
  }
  return note || 'done';
}

function renderMermaidLines(groups) {
  const lines = ['```mermaid', 'flowchart LR'];
  for (let i = 0; i < groups.length; i++) {
    const g = groups[i];
    const badge = g.finalVerdict
      ? ` · ${g.finalVerdict.toUpperCase()}`
      : g.failed
        ? ' · FAILED'
        : '';
    const line1 = escapeMermaid(`${g.name}${badge}`);
    const line2 = escapeMermaid(
      `${g.models.join(' ↔ ')} · ${formatDuration(g.durationMs)} (${g.sharePct}%)`
    );
    lines.push(`  s${i}["${line1}<br/>${line2}"]`);
    if (i > 0) lines.push(`  s${i - 1} --> s${i}`);
    if (g.fixRounds > 0) {
      const fixLabel = `${g.fixRounds} ${g.fixRounds === 1 ? 'fix' : 'fixes'}`;
      lines.push(`  s${i} -. "${fixLabel}" .-> s${i}`);
    }
  }
  lines.push('```');
  return lines.join('\n');
}

export function renderTraceMarkdown(traceData) {
  const summary = summarizeTrace(traceData);
  const name = traceData?.flowName || 'flow';
  const total = formatDuration(summary.totalMs);
  const heading = `### Agent Workflow Trace (\`cospan-flow: ${name}\` · \`${total}\`)`;
  if (!summary.steps.length) {
    return [
      TRACE_START_MARKER,
      heading,
      '',
      '> **Profile**: No recorded flow steps.',
      TRACE_END_MARKER,
    ].join('\n');
  }

  const rows = summary.steps.map((s, idx) => {
    const share = summary.totalMs > 0 ? Math.round((s.durationMs / summary.totalMs) * 100) : 0;
    const model = shortModelLabel(s.model, s.target, s.effort);
    return (
      `| ${idx + 1} | \`${cleanCell(s.stage, STAGE_CELL_MAX_CHARS)}\` ` +
      `| \`${cleanCell(model, MODEL_CELL_MAX_CHARS)}\` ` +
      `| ${formatDuration(s.durationMs)} | ${share}% | ${formatStepOutcome(s)} |`
    );
  });

  const stepUnit = summary.stepCount === 1 ? 'step' : 'steps';
  return [
    TRACE_START_MARKER,
    heading,
    '',
    `> **Profile**: ${summary.conclusion}`,
    '',
    renderMermaidLines(summary.groups),
    '',
    '<details>',
    `<summary>Step-by-step timing breakdown (${summary.stepCount} ${stepUnit})</summary>`,
    '',
    '| # | Stage | Model | Duration | Share | Outcome |',
    '| --- | --- | --- | ---: | ---: | --- |',
    ...rows,
    '</details>',
    TRACE_END_MARKER,
  ].join('\n');
}

export function upsertTraceBlock(doc, traceMarkdown) {
  const body = String(doc || '').trimEnd();
  const block = String(traceMarkdown || '').trim();
  if (!block) return body;
  if (TRACE_BLOCK_RE.test(body)) return body.replace(TRACE_BLOCK_RE, () => block);
  return body ? `${body}\n\n${block}` : block;
}

export function renderTraceFooter(traceData) {
  const summary = summarizeTrace(traceData);
  if (!summary.steps.length) return '';
  const name = traceData?.flowName || 'flow';
  const id = traceData?.flowId || 'unknown';
  const plainConclusion = summary.conclusion.replace(/\*\*/gu, '');
  const rows = summary.groups.map((g) => {
    const loops = g.fixRounds > 0 ? `${g.fixRounds} ${g.fixRounds === 1 ? 'fix' : 'fixes'}` : '-';
    const verdict = g.finalVerdict ? g.finalVerdict.toUpperCase() : g.failed ? 'FAILED' : '-';
    return (
      `| \`${g.name}\` | \`${g.models.join(' ↔ ')}\` | ${loops} ` +
      `| ${formatDuration(g.durationMs)} | ${g.sharePct}% | ${verdict} |`
    );
  });
  return [
    '---',
    `[cospan flow profile: ${name} | total ${formatDuration(summary.totalMs)} | ${id}]`,
    `Profile: ${plainConclusion}`,
    '',
    '| Stage | Models | Loops | Duration | Share | Verdict |',
    '| --- | --- | --- | ---: | ---: | --- |',
    ...rows,
    '',
    `Full diagram: \`cospan flow trace ${id} --markdown\``,
  ].join('\n');
}
