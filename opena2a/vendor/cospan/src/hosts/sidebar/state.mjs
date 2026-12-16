import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  cancelFlowDescendants,
  cancelJobTree,
  hasRunningDescendants,
  settleFlowDescendants,
} from '../../runtime/jobs/tree.mjs';
import { readFlowGraph } from '../../runtime/flow/board-graph.mjs';
import { diagnosticPacket, readTail } from '../../runtime/jobs/diagnostics.mjs';
import {
  liveJobStatus,
  loadState,
  pidAlive,
  repoRoot,
  unlinkJobArtifacts,
  updateTrajectoryState,
} from '../../runtime/jobs/store.mjs';
import {
  flowMemberEntries,
  globalBoardPage,
  groupJobHeaders,
  matchesSession,
  normalizeBoardKind,
  trajectoryHeaders,
} from './global-index.mjs';
import { boardSpecMeta, callerSessionFor, extractCleanTaskPrompt } from './board-spec.mjs';
import { excerpt } from '../../runtime/observation.mjs';
import { resolveFamilyTrajectories } from '../../runtime/jobs/repo-family.mjs';
import { readTextRetry } from '../../runtime/jobs/state-lock.mjs';
import { DEFAULT_CANCEL_GRACE_MS } from '../../runtime/jobs/worker-shared.mjs';

const PROMPT_DETAIL_BYTES = 4096;
const LATEST_TEXT_PREVIEW_BYTES = 320;
const RESULT_MAX_BYTES = 16384;
const LOG_TAIL_MAX_BYTES = 4096;

export function resolveBoardWorkspace(workspaceInput) {
  let candidate = typeof workspaceInput === 'string' ? workspaceInput.trim() : '';
  if (candidate.startsWith('file://')) {
    try {
      candidate = fileURLToPath(candidate);
    } catch {
      candidate = decodeURIComponent(candidate.replace(/^file:\/\//i, ''));
    }
  }
  if (!candidate) return repoRoot(process.cwd());
  try {
    if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
      candidate = path.dirname(candidate);
    }
  } catch {}
  return repoRoot(candidate);
}

function readJsonSafe(filePath) {
  if (!filePath) return null;
  try {
    return JSON.parse(readTextRetry(filePath));
  } catch {
    return null;
  }
}

function readHeadBounded(filePath, byteLimit) {
  if (!filePath) return { text: '', truncated: false };
  let fd;
  try {
    fd = fs.openSync(filePath, 'r');
    const size = fs.fstatSync(fd).size;
    if (size === 0) return { text: '', truncated: false };
    const readCap = Math.min(size, byteLimit * 4);
    const buf = Buffer.alloc(readCap);
    fs.readSync(fd, buf, 0, readCap, 0);
    const ex = excerpt(buf.toString('utf8'), byteLimit);
    return { text: ex.text, truncated: ex.truncated || size > readCap };
  } catch {
    return { text: '', truncated: false };
  } finally {
    if (fd !== undefined) fs.closeSync(fd);
  }
}

function extractProgressText(progress) {
  const raw = progress?.latest_text;
  if (typeof raw === 'string') return raw;
  if (raw && typeof raw.text === 'string') return raw.text;
  return '';
}

function computeElapsedMs(startedAt, finishedAt, status) {
  const startMs = Date.parse(startedAt || '');
  if (!Number.isFinite(startMs)) return 0;
  const endMs = status === 'running' ? Date.now() : Date.parse(finishedAt || '') || Date.now();
  return Math.max(0, endMs - startMs);
}

function enrichTerminalFields(job, status) {
  if (status === 'running') {
    return { finishedAt: job.finished_at || null, reason: job.reason || null };
  }
  const final = job.result_file ? readJsonSafe(`${job.result_file}.status.json`) : null;
  return {
    finishedAt: job.finished_at || final?.finished_at || null,
    reason: job.reason || final?.reason || null,
  };
}

function extractBoardProgressSummary(progress) {
  const touchedFiles = Array.isArray(progress?.touched_files)
    ? progress.touched_files.slice(0, 8).map((f) => excerpt(String(f), 160).text)
    : [];
  const rawLatest = extractProgressText(progress);
  return {
    phase: progress?.phase || null,
    touched_files: touchedFiles,
    recent_activities: Array.isArray(progress?.recent_activities)
      ? progress.recent_activities.slice(-5)
      : [],
    latest_text: rawLatest ? excerpt(rawLatest, LATEST_TEXT_PREVIEW_BYTES).text : '',
    last_event_at: progress?.last_event_at || null,
  };
}

function findJobInFamily(roots, jobId) {
  for (const entry of workspaceEntries(roots)) {
    const job = entry.jobs.find((j) => j.id === jobId);
    if (job) return { job, entry };
  }
  return null;
}

const FLOW_SUMMARY_KEYS = ['flow_id', 'parent_job_id', 'flow_stage', 'flow_role'];

function extractFlowSummary(job, familyEntry) {
  const out = {
    workspace_root: familyEntry?.workspace_root || job.cwd || null,
    worktree_name: familyEntry && !familyEntry.is_primary ? familyEntry.worktree_name : null,
  };
  for (const key of FLOW_SUMMARY_KEYS) if (job[key]) out[key] = job[key];
  return out;
}

const terminalCards = new Map();
const terminalStatuses = new Set(['done', 'error', 'canceled', 'attention']);

function buildBoardJobItem(job, normalizedCallerSessionId, familyEntry) {
  const status = liveJobStatus(job);
  const cacheKey = familyEntry.trajectory_dir + '/' + job.id;
  const resultStat = job.result_file && fs.statSync(job.result_file, { throwIfNoEntry: false });
  const resultMtime = resultStat?.mtimeMs ?? null;
  let card = terminalCards.get(cacheKey);
  if (
    !card ||
    card.status !== status ||
    card.finished !== job.finished_at ||
    card.resultMtime !== resultMtime ||
    !terminalStatuses.has(status)
  ) {
    const item = hydrateCard(job, status, resultMtime !== null);
    card = { item, status, finished: job.finished_at, resultMtime };
    if (terminalStatuses.has(status)) {
      // FIFO bounds long-lived sidecars without evicting every visible card at once.
      if (terminalCards.size >= 1000) terminalCards.delete(terminalCards.keys().next().value);
      terminalCards.set(cacheKey, card);
    }
  }
  const callerSession = callerSessionFor(job);
  return {
    ...card.item,
    caller_session_id: callerSession,
    ...extractFlowSummary(job, familyEntry),
    caller_match: Boolean(normalizedCallerSessionId && callerSession === normalizedCallerSessionId),
  };
}

function hydrateCard(job, status, hasResult) {
  const specMeta = boardSpecMeta(job);
  const progress = readJsonSafe(job.progress_file);
  const { finishedAt, reason } = enrichTerminalFields(job, status);
  return {
    id: job.id,
    target: job.target,
    status,
    model: job.model || null,
    effort: job.effort || null,
    readonly: Boolean(job.readonly),
    permissions: job.permissions || 'unrestricted',
    started_at: job.started_at || null,
    finished_at: finishedAt,
    elapsed_ms: computeElapsedMs(job.started_at, finishedAt, status),
    caller_host: job.caller_host || specMeta?.caller_host || null,
    prompt_preview: specMeta?.prompt_preview || '',
    ...extractBoardProgressSummary(progress),
    conversation_id: job.conversation_id || null,
    continued_from: job.continued_from || null,
    restarted_from: job.restarted_from || null,
    reason,
    has_result: hasResult,
  };
}

function compareBoardJobs(a, b) {
  const aRank = a.status === 'running' ? 0 : 1;
  const bRank = b.status === 'running' ? 0 : 1;
  if (aRank !== bRank) return aRank - bRank;
  const aTime = Date.parse(a.started_at || '') || 0;
  const bTime = Date.parse(b.started_at || '') || 0;
  if (bTime !== aTime) return bTime - aTime;
  return String(b.id || '').localeCompare(String(a.id || ''));
}

function boardRoots(input) {
  return [...new Set((Array.isArray(input) ? input : [input]).map(resolveBoardWorkspace))];
}

function workspaceEntries(roots) {
  const entries = new Map();
  for (const root of roots) {
    for (const entry of resolveFamilyTrajectories(root)) {
      if (!entries.has(entry.trajectory_dir)) {
        entries.set(entry.trajectory_dir, {
          ...entry,
          jobs: trajectoryHeaders(entry.trajectory_dir),
        });
      }
    }
  }
  return [...entries.values()];
}

function nonnegativeInt(value, fallback) {
  return Number.isSafeInteger(value) && value >= 0 ? value : fallback;
}

function localBoardPage(workspaceInput) {
  const roots = boardRoots(workspaceInput);
  return { workspace: roots[0] || '', groups: groupJobHeaders(workspaceEntries(roots)) };
}

export function listWorkspaceBoard(workspaceInput, options = {}) {
  const caller =
    typeof options.callerSessionId === 'string' ? options.callerSessionId.trim() || null : null;
  const sessionOnly = options.scope === 'session';
  const board =
    sessionOnly || options.repo
      ? globalBoardPage(workspaceInput, sessionOnly ? null : options.repo)
      : localBoardPage(workspaceInput);
  const kind = normalizeBoardKind(options.kind);
  const scoped = sessionOnly ? board.groups.filter((g) => matchesSession(g, caller)) : board.groups;
  const groups = kind === 'all' ? scoped : scoped.filter((g) => g.kind === kind);

  const running = groups.filter((g) => g.running);
  const recent = groups
    .filter((g) => !g.running)
    .sort((a, b) => b.started - a.started || b.id.localeCompare(a.id));
  const offset = nonnegativeInt(options.offset, 0);
  const limit = nonnegativeInt(options.limit, recent.length);
  const page = recent.slice(offset, offset + limit);
  const end = offset + page.length;
  // A long-running flow can finish below the cutoff while its page is open.
  const focusIndex = options.focusId ? recent.findIndex((g) => g.id === options.focusId) : -1;
  if (focusIndex >= 0 && (focusIndex < offset || focusIndex >= end)) page.push(recent[focusIndex]);
  const remaining = Math.max(0, recent.length - end - Number(focusIndex >= end));
  const jobs = [...running, ...page].flatMap((g) =>
    g.members.map(({ job, entry }) => {
      const item = buildBoardJobItem(job, caller, entry);
      if (job.flow_id && g.owner) item.flow_owner_root = g.owner;
      if (job.id === g.id && sessionOnly) item.caller_match = true;
      return item;
    })
  );
  return {
    workspace: board.workspace,
    caller_session_id: caller,
    updated_at: new Date().toISOString(),
    jobs: jobs.sort(compareBoardJobs),
    remaining,
  };
}

function sanitizeProgressDetail(progress) {
  if (!progress || typeof progress !== 'object') return null;
  const latest = extractProgressText(progress);
  return {
    phase: progress.phase || null,
    last_event_at: progress.last_event_at || null,
    touched_files: Array.isArray(progress.touched_files)
      ? progress.touched_files.slice(0, 25).map((f) => excerpt(String(f), 200).text)
      : [],
    recent_activities: Array.isArray(progress.recent_activities)
      ? progress.recent_activities.slice(-5)
      : [],
    latest_text: latest ? excerpt(latest, 2048, true).text : '',
    warnings: Array.isArray(progress.warnings) ? progress.warnings.slice(0, 5) : [],
  };
}

export function readBoardJobDetail(workspaceInput, jobId) {
  const roots = boardRoots(workspaceInput);
  const workspace = roots[0] || '';
  const targetId = typeof jobId === 'string' ? jobId.trim() : '';
  if (!targetId) {
    return { ok: false, workspace, job_id: null, error: 'Job ID is required.' };
  }
  const found = findJobInFamily(roots, targetId);
  if (!found) {
    return {
      ok: false,
      workspace,
      job_id: targetId,
      error: `No job "${targetId}" recorded in this workspace.`,
    };
  }
  const { job: rawJob, entry } = found;
  const item = buildBoardJobItem(rawJob, null, entry);
  const spec = readJsonSafe(rawJob.spec_file);
  const progress = sanitizeProgressDetail(readJsonSafe(rawJob.progress_file));
  const promptEx = excerpt(extractCleanTaskPrompt(spec?.prompt || ''), PROMPT_DETAIL_BYTES);
  const resultEx = readHeadBounded(rawJob.result_file, RESULT_MAX_BYTES);
  const enrichedRaw = { ...rawJob, finished_at: item.finished_at, reason: item.reason };
  const flowGraph = rawJob.target === 'flow' ? readFlowGraph({ job: rawJob, spec }) : null;

  return {
    ok: true,
    workspace,
    job_id: item.id,
    job: item,
    prompt: promptEx.text,
    prompt_truncated: promptEx.truncated,
    diagnostics: diagnosticPacket(enrichedRaw),
    progress,
    result_text: resultEx.text,
    result_truncated: resultEx.truncated,
    log_tail: readTail(rawJob.log_file, LOG_TAIL_MAX_BYTES),
    ...(flowGraph ? { flow_graph: flowGraph } : {}),
  };
}

const cancelFail = (id, status, message, extra) => ({
  ok: false,
  job_id: id,
  status,
  message,
  ...extra,
});

async function awaitJobTermination(workspace, targetId, waitMs) {
  const deadline = Date.now() + Math.max(0, waitMs);
  let lastDescError = null;
  while (Date.now() < deadline) {
    const { failed } = cancelFlowDescendants(targetId, workspace);
    if (failed.length) lastDescError = failed.map((e) => `${e.id}: ${e.error}`).join('; ');
    const current = (loadState(workspace).jobs || []).find((j) => j.id === targetId);
    const status = current ? liveJobStatus(current) : 'canceled';
    const settled =
      status !== 'running' &&
      !pidAlive(current?.pid) &&
      !hasRunningDescendants(targetId, workspace);
    if (settled) {
      const msg =
        status === 'canceled' ? `Canceled job ${targetId}.` : `Job ${targetId} is ${status}.`;
      return { ok: true, job_id: targetId, status, message: msg };
    }
    await new Promise((r) => setTimeout(r, 50));
  }
  if (lastDescError) {
    return cancelFail(targetId, 'running', `Failed to cancel descendant job(s): ${lastDescError}`);
  }
  const hasDesc = hasRunningDescendants(targetId, workspace);
  const tail = hasDesc ? 'descendant job(s) are still running.' : 'worker has not exited yet.';
  return cancelFail(
    targetId,
    'running',
    `Cancellation requested for job ${targetId}, but ${tail}`,
    {
      cancel_requested: true,
    }
  );
}

function tryCancelJobTree(targetId, targetWorkspace) {
  try {
    return cancelJobTree(targetId, targetWorkspace);
  } catch (err) {
    return { ok: false, status: null, error: err?.message || 'Failed to request cancellation.' };
  }
}

async function stopRemoteFlowChildren(roots, flowId, waitMs) {
  const members = flowMemberEntries(roots, flowId);
  const owner = members.find((e) => e.jobs.some((j) => j.id === flowId))?.repo_root;
  const remote = members.filter((e) => e.repo_root !== owner);
  if (!remote.length) return true;
  const activeIds = new Set(
    remote.flatMap((e) =>
      e.jobs
        .filter((j) => j.flow_id === flowId && j.status === 'running' && pidAlive(j.pid))
        .map((j) => j.id)
    )
  );
  const deadline = Date.now() + waitMs;
  const remoteRoots = new Set(remote.map((e) => e.repo_root));
  const result = await Promise.all(
    [...remoteRoots].map((root) => settleFlowDescendants(flowId, root, waitMs))
  );
  if (result.some((r) => !r.ok)) return false;
  // A worker publishes its status artifact before its terminal state record and process exit.
  // The next delete must see the same settled workers as the cancel response.
  while (
    remote.some((e) =>
      trajectoryHeaders(e.trajectory_dir).some(
        (j) => activeIds.has(j.id) && (j.status === 'running' || pidAlive(j.pid))
      )
    )
  ) {
    if (Date.now() >= deadline) return false;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  return true;
}

export async function cancelBoardJob(
  workspaceInput,
  jobId,
  { waitMs = DEFAULT_CANCEL_GRACE_MS, includeFlowRepos = false } = {}
) {
  const roots = boardRoots(workspaceInput);
  const targetId = typeof jobId === 'string' ? jobId.trim() : '';
  if (!targetId) return cancelFail(null, null, 'Job ID is required.');
  const found = findJobInFamily(roots, targetId);
  const targetWorkspace = found?.entry.workspace_root;
  if (!targetWorkspace)
    return cancelFail(targetId, null, `no job "${targetId}" in this repository`);
  const req = tryCancelJobTree(targetId, targetWorkspace);
  if (!req.ok) return cancelFail(targetId, req.status || null, req.error || 'Unable to cancel.');
  if (includeFlowRepos && found.job.target === 'flow') {
    if (!(await stopRemoteFlowChildren(roots, targetId, waitMs))) {
      return cancelFail(
        targetId,
        'running',
        'Cancellation requested. Some flow children could not be stopped.'
      );
    }
  }
  const hasDesc =
    Boolean(req.descendants?.length) || hasRunningDescendants(targetId, targetWorkspace);
  if (!req.changed && !hasDesc) {
    const message = `Job ${targetId} is not running (status: ${req.status}).`;
    return { ok: true, job_id: targetId, status: req.status, message };
  }
  return awaitJobTermination(targetWorkspace, targetId, waitMs);
}

function matchesDeletionTarget(job, targetId) {
  return Boolean(job) && (job.id === targetId || job.flow_id === targetId);
}

function isJobActive(job) {
  return liveJobStatus(job) === 'running' || pidAlive(job?.pid);
}

function collectDeletionBuckets(roots, targetId, includeFlowRepos) {
  const buckets = [];
  let hasRunning = false;
  const entries = includeFlowRepos ? flowMemberEntries(roots, targetId) : workspaceEntries(roots);
  for (const entry of entries) {
    const matched = entry.jobs.filter((j) => matchesDeletionTarget(j, targetId));
    if (!matched.length) continue;
    if (matched.some(isJobActive)) hasRunning = true;
    // Remove the parent last so an interrupted deletion can be retried from the same flow.
    if (matched.some((j) => j.id === targetId)) buckets.push(entry);
    else buckets.unshift(entry);
  }
  return { buckets, hasRunning };
}

export function deleteBoardJob(workspaceInput, jobId, { includeFlowRepos = false } = {}) {
  const roots = boardRoots(workspaceInput);
  const targetId = typeof jobId === 'string' ? jobId.trim() : '';
  if (!targetId) return cancelFail(null, null, 'Job ID is required.');
  const { buckets, hasRunning } = collectDeletionBuckets(roots, targetId, includeFlowRepos);
  if (!buckets.length) {
    return cancelFail(targetId, null, `No job "${targetId}" recorded in this workspace.`);
  }
  if (hasRunning) {
    return cancelFail(
      targetId,
      'running',
      `Cannot delete running job "${targetId}" — stop it first.`
    );
  }
  const deletedIds = [];
  for (const entry of buckets) {
    const res = updateTrajectoryState(entry.trajectory_dir, (state) => {
      const victims = (state.jobs || []).filter((j) => matchesDeletionTarget(j, targetId));
      if (!victims.length) return { running: false, removed: [] };
      if (victims.some(isJobActive)) return { running: true, removed: [] };
      const victimIds = new Set(victims.map((j) => j.id));
      state.jobs = (state.jobs || []).filter((j) => !victimIds.has(j.id));
      for (const v of victims) {
        if (state.sessions) delete state.sessions[v.id];
      }
      return { running: false, removed: victims };
    });
    if (res.running) {
      return cancelFail(
        targetId,
        'running',
        `Cannot delete running job "${targetId}" — stop it first.`
      );
    }
    for (const v of res.removed) {
      unlinkJobArtifacts(v);
      terminalCards.delete(entry.trajectory_dir + '/' + v.id);
      deletedIds.push(v.id);
    }
  }
  if (!deletedIds.length) {
    return cancelFail(targetId, null, `No job "${targetId}" recorded in this workspace.`);
  }
  return {
    ok: true,
    job_id: targetId,
    deleted_ids: deletedIds,
    message: `Deleted ${deletedIds.length} job record(s).`,
  };
}
