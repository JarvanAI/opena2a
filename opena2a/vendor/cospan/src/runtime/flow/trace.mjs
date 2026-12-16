import fs from 'node:fs';
import path from 'node:path';
import { die } from '../jobs/contract.mjs';
import { collectTransitiveDescendants } from '../jobs/tree.mjs';
import {
  liveJobStatus,
  loadState,
  lookupJob,
  repoRoot,
  workspaceStateDir,
} from '../jobs/store.mjs';
import { atomicJSON, readTextRetry } from '../jobs/state-lock.mjs';
import {
  normalizeStep,
  parseIsoMs,
  renderTraceFooter,
  renderTraceMarkdown,
  summarizeTrace,
  upsertTraceBlock,
} from './trace-render.mjs';

export { renderTraceFooter, renderTraceMarkdown, summarizeTrace, upsertTraceBlock };

let nextStageGroupSeq = 0;

export function createStageGroupId(stage) {
  nextStageGroupSeq += 1;
  return `${stage}#${nextStageGroupSeq}`;
}

export function mergeSpawnedFlowJobs(flowId, steps, root) {
  if (!flowId || !root) return steps;
  let descendants;
  try {
    descendants = collectTransitiveDescendants(flowId, root);
  } catch {
    return steps;
  }
  const recordedIds = new Set(steps.map((s) => s.jobId).filter(Boolean));
  const groupByJobId = new Map(
    steps.filter((s) => s.jobId && s.groupId).map((s) => [s.jobId, s.groupId])
  );
  const spawned = [];
  for (const { job } of descendants) {
    if (job.flow_id !== flowId || !job.parent_job_id || job.parent_job_id === flowId) continue;
    if (recordedIds.has(job.id)) continue;
    const status = liveJobStatus(job);
    const stageBase = job.flow_stage || 'orchestrate';
    const role = job.flow_role || job.target || 'worker';
    spawned.push(
      normalizeStep({
        stage: `${stageBase}:${role}`,
        groupId: groupByJobId.get(job.parent_job_id) || null,
        role,
        target: job.target,
        model: job.model || null,
        effort: job.effort || null,
        jobId: job.id,
        status,
        startedAt: job.started_at || null,
        finishedAt: job.finished_at || null,
      })
    );
  }
  if (!spawned.length) return steps;
  const combined = [...steps, ...spawned].map((step, idx) => ({ step, idx }));
  combined.sort((a, b) => {
    const am = parseIsoMs(a.step.startedAt);
    const bm = parseIsoMs(b.step.startedAt);
    if (Number.isFinite(am) && Number.isFinite(bm) && am !== bm) return am - bm;
    return a.idx - b.idx;
  });
  return combined.map((e) => e.step);
}

export function createFlowTrace({
  flowId,
  flowName,
  startedAt = new Date().toISOString(),
  traceFile = null,
  root = null,
}) {
  const steps = [];
  let finishedAt = null;
  const rawPayload = () => ({
    version: 1,
    flowId,
    flowName,
    startedAt,
    finishedAt,
    steps: [...steps],
  });
  const flush = () => {
    if (!traceFile) return;
    try {
      atomicJSON(traceFile, rawPayload());
    } catch {}
  };
  const api = {
    flowId,
    flowName,
    startedAt,
    traceFile,
    get steps() {
      return steps;
    },
    record(step) {
      const normalized = normalizeStep(step);
      steps.push(normalized);
      flush();
      return normalized;
    },
    finish(ts = new Date().toISOString(), { flush: shouldFlush = true } = {}) {
      finishedAt = ts;
      if (shouldFlush) flush();
    },
    toJSON(overrideRoot = root) {
      const base = rawPayload();
      const mergedSteps = overrideRoot
        ? mergeSpawnedFlowJobs(flowId, base.steps, overrideRoot)
        : base.steps;
      const enriched = { ...base, steps: mergedSteps };
      return { ...enriched, summary: summarizeTrace(enriched) };
    },
    toMarkdown() {
      return renderTraceMarkdown(api.toJSON());
    },
    upsertIn(doc) {
      return upsertTraceBlock(doc, api.toMarkdown());
    },
    toFooter() {
      return renderTraceFooter(api.toJSON());
    },
  };
  return api;
}

export function recordTraceStep(ctx, step) {
  if (ctx?.closed) return;
  if (ctx?.trace && typeof ctx.trace.record === 'function') {
    ctx.trace.record(step);
  }
}

export function traceFilePath(flowId, root = repoRoot()) {
  return path.join(workspaceStateDir(root), 'jobs', `${flowId}.trace.json`);
}

export function saveFlowTrace(trace, root = repoRoot()) {
  if (!trace?.flowId) return null;
  trace.finish(undefined, { flush: false });
  const file = traceFilePath(trace.flowId, root);
  const diskPayload = { ...trace.toJSON(root) };
  delete diskPayload.summary;
  atomicJSON(file, diskPayload);
  return file;
}

function resolveFlowRecord(flowId, root) {
  if (flowId) {
    const found = lookupJob(flowId, root);
    if (!found) die(`no flow "${flowId}" recorded in this repository`);
    return found;
  }
  const latestFlow = [...(loadState(root).jobs || [])].reverse().find((j) => j.target === 'flow');
  if (!latestFlow) die('no cospan flows recorded in this repository');
  return { job: latestFlow, root };
}

export function loadFlowTrace(flowId, root = repoRoot()) {
  const { job, root: jobRoot } = resolveFlowRecord(flowId, root);
  if (job.target !== 'flow') {
    die(`job "${job.id}" is a "${job.target}" job, not a flow (pass a flow-xxxx id)`);
  }
  const savedPath = traceFilePath(job.id, jobRoot);
  if (fs.existsSync(savedPath)) {
    const parsed = JSON.parse(readTextRetry(savedPath));
    const steps = mergeSpawnedFlowJobs(job.id, parsed.steps || [], jobRoot);
    const enriched = { ...parsed, steps };
    return { ...enriched, summary: summarizeTrace(enriched) };
  }
  if (liveJobStatus(job) === 'running') {
    const base = {
      version: 1,
      flowId: job.id,
      flowName: job.model || 'flow',
      startedAt: job.started_at || null,
      finishedAt: null,
      steps: [],
    };
    return { ...base, summary: summarizeTrace(base) };
  }
  die(`trace file not found for flow "${job.id}" (${savedPath})`);
}

export function runFlowTraceCommand(opts, flowId) {
  const data = loadFlowTrace(flowId, repoRoot(process.cwd()));
  if (opts.json) {
    process.stdout.write(JSON.stringify(data, null, 2) + '\n');
    return;
  }
  if (opts.markdown) {
    process.stdout.write(renderTraceMarkdown(data) + '\n');
    return;
  }
  const footer = renderTraceFooter(data);
  const text = footer || `Flow ${data.flowId} (${data.flowName}): no recorded steps.`;
  process.stdout.write(text + '\n');
}
