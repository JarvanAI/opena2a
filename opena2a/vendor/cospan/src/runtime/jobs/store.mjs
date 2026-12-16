import fs from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { workspaceTrajectoryDir } from '../targets/config.mjs';
import { sh } from './envelope.mjs';
import { registerRepoTrajectory, resolveFamilyTrajectories } from './repo-family.mjs';
import {
  atomicJSON,
  fileExistsRetry,
  readTextRetry,
  replaceFile,
  withStateLock,
} from './state-lock.mjs';
import { die, MAX_RETAINED_JOBS } from './contract.mjs';

const TERMINAL_STATUSES = new Set(['done', 'canceled', 'error', 'attention']);
const repoRootCache = new Map();

export function repoRoot(cwd = process.cwd()) {
  if (repoRootCache.has(cwd)) return repoRootCache.get(cwd);
  const r = sh('git', ['rev-parse', '--show-toplevel'], { cwd });
  const root = r.code === 0 && r.out ? path.normalize(r.out) : path.resolve(cwd);
  repoRootCache.set(cwd, root);
  return root;
}

/**
 * Out-of-workspace trajectory & state directory (`~/.cospan/trajectories/<slug>-<sha256_16>/`).
 * Keeps user repositories 100% clean while preserving state and raw delegation trajectories.
 */
export function workspaceStateDir(root = repoRoot()) {
  const dir = workspaceTrajectoryDir(root);
  fs.mkdirSync(path.join(dir, 'jobs'), { recursive: true });
  return dir;
}

function stateFilePath(root = repoRoot()) {
  return path.join(workspaceStateDir(root), 'state.json');
}

export function loadState(root = repoRoot()) {
  const file = stateFilePath(root);
  let raw;
  try {
    raw = readTextRetry(file);
  } catch (error) {
    if (error?.code === 'ENOENT') return { jobs: [], sessions: {} };
    throw error;
  }
  const parsed = JSON.parse(raw);
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error(`Invalid cospan state file: ${file}`);
  }
  return parsed;
}

export function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 1) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === 'EPERM';
  }
}

function readFinalStatusMeta(job) {
  if (!job?.result_file) return null;
  try {
    return JSON.parse(readTextRetry(job.result_file + '.status.json'));
  } catch {
    return null;
  }
}

export function liveJobStatus(job) {
  if (TERMINAL_STATUSES.has(job.status)) return job.status;
  const final = readFinalStatusMeta(job);
  if (final && TERMINAL_STATUSES.has(final.status)) return final.status;
  if (pidAlive(job.pid)) return 'running';
  return !job.spec_file && fileExistsRetry(job.result_file) ? 'done' : 'crashed';
}

export function refreshJobs(state) {
  for (const job of state.jobs || []) job.status = liveJobStatus(job);
}

function unlinkFlowRosterArtifacts(old) {
  if (old.target !== 'flow' || !old.spec_file || !old.id) return;
  const jobsDir = path.dirname(old.spec_file);
  const prefix = `${old.id}-`;
  try {
    for (const name of fs.readdirSync(jobsDir)) {
      if (name.startsWith(prefix) && name.endsWith('.roster.json')) {
        try {
          fs.unlinkSync(path.join(jobsDir, name));
        } catch {}
      }
    }
  } catch {}
}

export function unlinkJobArtifacts(old) {
  const artifacts = [
    old.spec_file,
    old.spec_file ? `${old.spec_file}.cancel` : null,
    old.events_file,
    old.progress_file,
    old.result_file,
    old.result_file ? `${old.result_file}.status.json` : null,
    old.spec_file ? old.spec_file.replace(/\.spec\.json$/u, '.trace.json') : null,
    old.log_file,
  ];
  for (const f of artifacts) {
    if (!f) continue;
    try {
      fs.unlinkSync(f);
    } catch {}
  }
  unlinkFlowRosterArtifacts(old);
}

function terminalCompletedMs(job) {
  const direct = Date.parse(job.finished_at || '');
  if (Number.isFinite(direct)) return direct;
  const final = readFinalStatusMeta(job);
  const fromStatus = Date.parse(final?.finished_at || '');
  if (Number.isFinite(fromStatus)) return fromStatus;
  const start = Date.parse(job.started_at || '');
  return Number.isFinite(start) ? start : 0;
}

function terminalCompletedSeq(job) {
  if (Number.isInteger(job.completed_seq)) return job.completed_seq;
  if (!TERMINAL_STATUSES.has(job.status) && readFinalStatusMeta(job)) {
    return Number.MAX_SAFE_INTEGER;
  }
  return 0;
}

function pruneOldJobs(jobs) {
  if (!Array.isArray(jobs)) return [];
  const terminal = [];
  for (let i = 0; i < jobs.length; i++) {
    if (liveJobStatus(jobs[i]) !== 'running') {
      terminal.push({
        job: jobs[i],
        idx: i,
        completedMs: terminalCompletedMs(jobs[i]),
        seq: terminalCompletedSeq(jobs[i]),
      });
    }
  }
  if (terminal.length <= MAX_RETAINED_JOBS) return jobs;
  terminal.sort((a, b) => a.completedMs - b.completedMs || a.seq - b.seq || a.idx - b.idx);
  const evictable = terminal.slice(0, terminal.length - MAX_RETAINED_JOBS).map((e) => e.job);
  const evictedIds = new Set(evictable.map((j) => j.id));
  for (const old of evictable) unlinkJobArtifacts(old);
  return jobs.filter((j) => !evictedIds.has(j.id));
}

export function updateTrajectoryState(trajDir, mutator) {
  fs.mkdirSync(path.join(trajDir, 'jobs'), { recursive: true });
  const lock = path.join(trajDir, 'state.lock');
  const file = path.join(trajDir, 'state.json');
  return withStateLock(lock, () => {
    let state = { jobs: [], sessions: {} };
    try {
      const parsed = JSON.parse(readTextRetry(file));
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error(`Invalid cospan state file: ${file}`);
      }
      state = parsed;
    } catch (error) {
      if (error?.code !== 'ENOENT') throw error;
    }
    state.jobs ||= [];
    state.sessions ||= {};
    const result = mutator(state);
    state.jobs = pruneOldJobs(state.jobs);
    const tmp = `${file}.tmp-${process.pid}`;
    fs.writeFileSync(tmp, JSON.stringify(state, null, 2) + '\n');
    replaceFile(tmp, file);
    return result;
  });
}

export function updateState(mutator, root = repoRoot()) {
  const result = updateTrajectoryState(workspaceStateDir(root), mutator);
  try {
    registerRepoTrajectory(root);
  } catch {}
  return result;
}

export function makeJobId(target) {
  const stamp = new Date()
    .toISOString()
    .replace(/[-:TZ.]/g, '')
    .slice(2, 14);
  return `${target}-${stamp}-${randomUUID().slice(0, 6)}`;
}

export function loadTrajectoryJobs(trajDir, { strict = false } = {}) {
  const file = path.join(trajDir, 'state.json');
  if (!fs.existsSync(file)) return [];
  try {
    const parsed = JSON.parse(readTextRetry(file));
    if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.jobs)) {
      throw new Error(`Invalid state file structure: ${file}`);
    }
    return parsed.jobs;
  } catch (err) {
    if (err?.code === 'ENOENT') return [];
    if (strict) throw err;
    return [];
  }
}

export function lookupJob(id, root = repoRoot()) {
  const localJobs = loadState(root).jobs || [];
  if (!id) {
    const latest = localJobs.at(-1) || null;
    return latest ? { job: latest, root } : null;
  }
  const localJob = localJobs.find((j) => j.id === id);
  if (localJob) return { job: localJob, root };
  for (const entry of resolveFamilyTrajectories(root)) {
    if (entry.is_primary) continue;
    const siblingJob = loadTrajectoryJobs(entry.trajectory_dir).find((j) => j.id === id);
    if (siblingJob) return { job: siblingJob, root: entry.workspace_root };
  }
  return null;
}

export function resolveJob(id, root = repoRoot()) {
  const found = lookupJob(id, root);
  if (!found) {
    die(
      id
        ? `no job "${id}" recorded in this repository`
        : 'no cospan jobs recorded in this repository'
    );
  }
  return found;
}

export function findJob(id, root = repoRoot()) {
  return resolveJob(id, root).job;
}

export function updateJob(jobId, fields, root) {
  return updateState((state) => {
    const job = state.jobs.find((j) => j.id === jobId);
    if (job) Object.assign(job, typeof fields === 'function' ? fields(job) : fields);
    return job;
  }, root);
}

export function finishJob(jobId, bodyOrBuilder, fieldsOrBuilder, root) {
  const current = findJob(jobId, root);
  const finishedAt = new Date().toISOString();
  const extra = typeof fieldsOrBuilder === 'function' ? fieldsOrBuilder(current) : fieldsOrBuilder;
  const preview = { ...current, ...extra, finished_at: finishedAt };
  const body = typeof bodyOrBuilder === 'function' ? bodyOrBuilder(preview) : bodyOrBuilder;

  const tmpResult = `${current.result_file}.tmp-${process.pid}`;
  fs.writeFileSync(tmpResult, body);
  replaceFile(tmpResult, current.result_file);

  atomicJSON(current.result_file + '.status.json', {
    status: preview.status,
    reason: preview.reason || null,
    finished_at: finishedAt,
    warnings: Boolean(preview.warnings),
    ...(preview.native ? { native: preview.native } : {}),
  });

  return updateState((state) => {
    const job = state.jobs.find((j) => j.id === jobId);
    if (!job) return null;
    const seq = (Number.isInteger(state.completed_seq) ? state.completed_seq : 0) + 1;
    state.completed_seq = seq;
    Object.assign(job, extra, { finished_at: finishedAt, completed_seq: seq });
    return job;
  }, root);
}
