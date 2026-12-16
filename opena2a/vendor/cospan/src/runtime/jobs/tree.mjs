import fs from 'node:fs';
import { liveJobStatus, loadState, loadTrajectoryJobs, repoRoot, updateState } from './store.mjs';
import { compareProcessIdentity, processIdentity } from './process-tree.mjs';
import { resolveFamilyTrajectories } from './repo-family.mjs';
import { DEFAULT_CANCEL_GRACE_MS } from './worker-shared.mjs';

function checkMatchingWorkerIdentity(targetJob, preChecked) {
  const identity = targetJob.worker_identity;
  if (!identity) return { ok: true };
  const current = preChecked && preChecked.pid === targetJob.pid ? preChecked.identity : null;
  if (identity.pid !== targetJob.pid || compareProcessIdentity(current, identity) === 'mismatch') {
    return {
      ok: false,
      error: 'worker identity no longer matches this job; refusing to signal a reused PID',
    };
  }
  return { ok: true };
}

export function requestSafeJobCancellation(
  id,
  root,
  { getProcessIdentity = processIdentity } = {}
) {
  const preJob = (loadState(root).jobs || []).find((j) => j.id === id) || null;
  const preChecked =
    preJob?.worker_identity && liveJobStatus(preJob) === 'running'
      ? {
          pid: preJob.pid,
          identity: getProcessIdentity(preJob.pid, { expectedBorn: preJob.worker_identity.born }),
        }
      : null;
  return updateState((state) => {
    const targetJob = state.jobs?.find((j) => j.id === id);
    if (!targetJob) {
      return {
        ok: false,
        notFound: true,
        status: null,
        error: `no job "${id}" in this repository`,
      };
    }
    const status = liveJobStatus(targetJob);
    if (status !== 'running') {
      return { ok: true, changed: false, job: targetJob, status };
    }
    if (!targetJob.spec_file) {
      return { ok: false, status, error: 'job has no spec_file cancellation channel' };
    }
    const idCheck = checkMatchingWorkerIdentity(targetJob, preChecked);
    if (!idCheck.ok) {
      return { ok: false, status, error: idCheck.error };
    }
    targetJob.cancel_requested_at ||= new Date().toISOString();
    fs.writeFileSync(targetJob.spec_file + '.cancel', targetJob.cancel_requested_at);
    return { ok: true, changed: true, job: targetJob, status };
  }, root);
}

export function terminateVerifiedWorker(job, { getProcessIdentity = processIdentity } = {}) {
  // Worker registers SIGTERM handlers right before publishing worker_started_at;
  // gating on it avoids killing a booting worker before it can write a canceled report.
  if (!job.worker_started_at) return;
  if (!job.worker_identity || process.platform === 'win32') return;
  const current = getProcessIdentity(job.pid, { expectedBorn: job.worker_identity.born });
  if (compareProcessIdentity(current, job.worker_identity) === 'match') {
    try {
      process.kill(current.pid, 'SIGTERM');
    } catch {}
  }
}

function collectFamilyJobEntries(root, { strict = false } = {}) {
  const byId = new Map();
  const readErrors = [];
  for (const entry of resolveFamilyTrajectories(root)) {
    const wsRoot = entry.workspace_root;
    let jobs;
    try {
      jobs = loadTrajectoryJobs(entry.trajectory_dir, { strict });
    } catch (err) {
      readErrors.push({
        id: wsRoot,
        error: `unreadable trajectory state (${err?.message || err})`,
      });
      continue;
    }
    for (const job of jobs) {
      if (job?.id && !byId.has(job.id)) byId.set(job.id, { job, wsRoot });
    }
  }
  return { entries: [...byId.values()], readErrors };
}

function scanTransitiveDescendants(rootId, root, { strict = false } = {}) {
  if (!rootId) return { descendants: [], readErrors: [] };
  const { entries, readErrors } = collectFamilyJobEntries(root, { strict });
  const visited = new Set([rootId]);
  for (let changed = true; changed;) {
    changed = false;
    for (const { job } of entries) {
      if (visited.has(job.id)) continue;
      if (visited.has(job.parent_job_id) || visited.has(job.flow_id)) {
        visited.add(job.id);
        changed = true;
      }
    }
  }
  visited.delete(rootId);
  return { descendants: entries.filter(({ job }) => visited.has(job.id)), readErrors };
}

export function collectTransitiveDescendants(rootId, root = repoRoot()) {
  return scanTransitiveDescendants(rootId, root).descendants;
}

export function listRunningDescendants(rootId, root = repoRoot(), { strict = false } = {}) {
  const { descendants, readErrors } = scanTransitiveDescendants(rootId, root, { strict });
  const running = descendants.filter(({ job }) => liveJobStatus(job) === 'running');
  return { running, readErrors };
}

export function hasRunningDescendants(parentOrFlowId, root = repoRoot()) {
  return listRunningDescendants(parentOrFlowId, root).running.length > 0;
}

export function cancelFlowDescendants(parentOrFlowId, root = repoRoot(), opts) {
  if (!parentOrFlowId) return { canceled: [], failed: [] };
  const { running, readErrors } = listRunningDescendants(parentOrFlowId, root, { strict: true });
  const canceled = [];
  const failed = [...readErrors];
  for (const { job, wsRoot } of running) {
    try {
      const res = requestSafeJobCancellation(job.id, wsRoot, opts);
      if (!res.ok) {
        failed.push({ id: job.id, error: res.error || 'Unable to cancel descendant job.' });
      } else if (res.changed) {
        terminateVerifiedWorker(res.job);
        canceled.push(job.id);
      }
    } catch (err) {
      failed.push({ id: job.id, error: err?.message || 'Failed to request cancellation.' });
    }
  }
  return { canceled, failed };
}

export async function settleFlowDescendants(
  parentOrFlowId,
  root = repoRoot(),
  graceMs = DEFAULT_CANCEL_GRACE_MS,
  opts
) {
  const canceledIds = new Set();
  const failedMap = new Map();
  const scan = () => {
    const res = cancelFlowDescendants(parentOrFlowId, root, opts);
    for (const cid of res.canceled) canceledIds.add(cid);
    for (const err of res.failed) failedMap.set(err.id, err.error);
  };
  const initial = listRunningDescendants(parentOrFlowId, root, { strict: true });
  if (initial.running.length === 0 && initial.readErrors.length === 0) {
    return { ok: true, canceled: [], remaining: [], failed: [] };
  }
  const deadline = Date.now() + Math.max(0, graceMs);
  scan();
  while (Date.now() < deadline && hasRunningDescendants(parentOrFlowId, root)) {
    await new Promise((r) => setTimeout(r, 80));
    scan();
  }
  const finalScan = listRunningDescendants(parentOrFlowId, root, { strict: true });
  for (const err of finalScan.readErrors) failedMap.set(err.id, err.error);
  const remaining = finalScan.running.map(({ job }) => job.id);
  const failed = [...failedMap.entries()].map(([id, error]) => ({ id, error }));
  return {
    ok: remaining.length === 0 && failed.length === 0,
    canceled: [...canceledIds],
    remaining,
    failed,
  };
}

export function cancelJobTree(id, root, opts) {
  const res = requestSafeJobCancellation(id, root, opts);
  if (!res.ok) return res;
  const { canceled: descendants, failed: descendantErrors } = cancelFlowDescendants(id, root, opts);
  if (res.changed) terminateVerifiedWorker(res.job);
  if (descendantErrors.length > 0) {
    const detail = descendantErrors.map((e) => `${e.id}: ${e.error}`).join('; ');
    return {
      ...res,
      ok: false,
      descendants,
      descendantErrors,
      error: `Failed to cancel descendant job(s): ${detail}`,
    };
  }
  return { ...res, descendants, descendantErrors: [] };
}
