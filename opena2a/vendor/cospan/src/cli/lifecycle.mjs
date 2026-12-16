import { collectUniqueWaitIds, waitForBatchJobs } from '../runtime/jobs/batch-wait.mjs';
import {
  DEFAULT_WAIT_TIMEOUT,
  die,
  durationToMs,
  JOB_EXIT_CODES,
} from '../runtime/jobs/contract.mjs';
import { renderJobResponse } from '../runtime/jobs/diagnostics.mjs';
import { fileExistsRetry } from '../runtime/jobs/state-lock.mjs';
import {
  findJob,
  liveJobStatus,
  loadState,
  lookupJob,
  pidAlive,
  refreshJobs,
  repoRoot,
  resolveJob,
} from '../runtime/jobs/store.mjs';
import { DEFAULT_CANCEL_GRACE_MS } from '../runtime/jobs/worker-shared.mjs';
import {
  cancelFlowDescendants,
  cancelJobTree,
  hasRunningDescendants,
  listRunningDescendants,
  terminateVerifiedWorker,
} from '../runtime/jobs/tree.mjs';

const SIGNAL_CANCEL_GRACE_MS = DEFAULT_CANCEL_GRACE_MS + 5_000;

function attachSignalCancel(jobId, getRoot) {
  const state = { triggered: false, signaledWorker: false, deadline: null };
  const onSignal = () => {
    if (state.triggered) {
      process.exit(JOB_EXIT_CODES.canceled);
    }
    state.triggered = true;
    try {
      const res = cancelJobTree(jobId, getRoot());
      if (res.ok && res.changed && res.job?.worker_started_at) {
        state.signaledWorker = true;
      }
    } catch {}
    state.deadline = Date.now() + SIGNAL_CANCEL_GRACE_MS;
  };
  process.on('SIGINT', onSignal);
  process.on('SIGTERM', onSignal);
  return {
    state,
    detach() {
      process.removeListener('SIGINT', onSignal);
      process.removeListener('SIGTERM', onSignal);
    },
  };
}

export async function waitForSingleJob(
  initialId,
  { root = repoRoot(), budget, cancelOnSignal = false } = {}
) {
  let jobRoot = root;
  const findTarget = (lookupId) => {
    const found = lookupJob(lookupId, jobRoot);
    if (found) jobRoot = found.root;
    return found?.job || null;
  };
  let job = findTarget(initialId);
  if (!job) {
    die(
      initialId
        ? `no job "${initialId}" in this repository`
        : 'no cospan jobs recorded in this repository'
    );
  }
  const targetId = job.id;

  const sig = cancelOnSignal ? attachSignalCancel(targetId, () => jobRoot) : null;
  try {
    const pollMs = 200;
    const start = Date.now();
    let status = liveJobStatus(job);
    while (status === 'running') {
      const limit = sig?.state.deadline ?? start + budget;
      const remaining = limit - Date.now();
      if (remaining <= 0) break;
      await new Promise((r) => setTimeout(r, Math.min(pollMs, remaining)));
      job = findTarget(targetId);
      if (!job) die('job record disappeared from state.json');
      status = liveJobStatus(job);
      if (sig?.state.triggered && !sig.state.signaledWorker && status === 'running') {
        if (job.worker_started_at) {
          terminateVerifiedWorker(job);
          sig.state.signaledWorker = true;
        }
      }
    }
    return renderJobResponse(job, { root: jobRoot });
  } finally {
    sig?.detach();
  }
}

export async function cmdWait(opts) {
  const ids = collectUniqueWaitIds(opts);
  const timeout = opts.timeout || DEFAULT_WAIT_TIMEOUT;
  const budget = durationToMs(timeout);
  if (!Number.isFinite(budget) || budget < 0)
    die(`invalid --timeout "${timeout}" (examples: 100s, 20m)`);

  const jobRoot = repoRoot();
  if (ids.length > 1) {
    return waitForBatchJobs(ids, { root: jobRoot, budget });
  }
  return waitForSingleJob(ids[0] || null, { root: jobRoot, budget });
}

export function cmdObserve(opts) {
  const id = opts._[0] || opts.id || null;
  const { job, root } = resolveJob(id);
  renderJobResponse(job, { observeOnly: true, root });
}

export function cmdResult(opts) {
  const root = repoRoot();
  const id = opts._[0] || opts.id || null;
  let jobRoot = root;
  let job = null;
  if (id) {
    const found = lookupJob(id, root);
    if (found) {
      job = { ...found.job, status: liveJobStatus(found.job) };
      jobRoot = found.root;
    }
  } else {
    const state = loadState(root);
    refreshJobs(state);
    job = [...(state.jobs || [])].reverse().find((j) => j.status !== 'running') || null;
  }
  if (!job)
    die(id ? `no job "${id}" in this repository` : 'no finished cospan jobs in this repository');
  if (job.status === 'running') {
    die(
      `job ${job.id} is still running — collect with \`cospan wait ${job.id}\` ` +
        `or peek with \`cospan observe ${job.id}\``
    );
  }
  if (!fileExistsRetry(job.result_file)) {
    die(`job ${job.id} (${job.status}) has no stored result. Log: ${job.log_file}`);
  }
  renderJobResponse(job, { root: jobRoot });
  process.exitCode = job.status === 'attention' ? 5 : 0;
}

export function cmdStatus(opts) {
  const root = repoRoot();
  const id = opts._[0] || opts.id || null;

  if (id) {
    const found = lookupJob(id, root);
    if (!found) die(`no job "${id}" in this repository`);
    const job = { ...found.job, status: liveJobStatus(found.job) };
    process.stdout.write(JSON.stringify(job, null, 2) + '\n');
    process.exitCode = JOB_EXIT_CODES[job.status] ?? 1;
    return;
  }

  const state = loadState(root);
  refreshJobs(state);
  const jobs = state.jobs || [];

  if (!jobs.length) {
    process.stdout.write('No cospan jobs recorded in this repository.\n');
    return;
  }
  process.stdout.write('id | target | access | status | started | finished\n');
  for (const j of jobs.slice(-20)) {
    const access = j.readonly ? 'readonly' : 'writable';
    const finished = j.finished_at || '-';
    process.stdout.write(
      `${j.id} | ${j.target} | ${access} | ${j.status} | ${j.started_at} | ${finished}\n`
    );
  }
}

async function waitForCancelTreeSettlement(id, targetRoot, rootChanged) {
  const deadline = Date.now() + 10000;
  let lastDescError = null;
  while (Date.now() < deadline) {
    const descRes = cancelFlowDescendants(id, targetRoot);
    if (descRes.failed.length > 0) {
      lastDescError = descRes.failed.map((e) => `${e.id}: ${e.error}`).join('; ');
    }
    const current = findJob(id, targetRoot);
    const status = liveJobStatus(current);
    const rootSettled = rootChanged
      ? status === 'canceled' && !pidAlive(current.pid)
      : status !== 'running';
    if (rootSettled && !hasRunningDescendants(id, targetRoot)) return { ok: true };
    if (rootChanged && status !== 'running' && status !== 'canceled') {
      die(
        `Cancellation requested, but job transitioned to ${status}; ` +
          `inspect \`cospan observe ${id}\`.`
      );
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  const { running } = listRunningDescendants(id, targetRoot);
  const remaining = running.map(({ job }) => job.id);
  if (lastDescError) die(`Failed to cancel descendant job(s): ${lastDescError}`);
  if (remaining.length > 0) {
    die(
      `Cancellation requested, but descendant job(s) still running: ${remaining.join(', ')}; ` +
        `inspect \`cospan observe ${id}\`.`
    );
  }
  die(
    'Cancellation requested, but worker has not published a terminal report yet; ' +
      `inspect \`cospan observe ${id}\`.`
  );
}

export async function cmdCancel(opts) {
  const id = opts._[0] || opts.id;
  if (!id) die('`cancel` requires a job id (see `cospan status`)');
  const found = lookupJob(id, repoRoot());
  if (!found) die(`no job "${id}" in this repository`);
  const targetRoot = found.root;
  const res = cancelJobTree(id, targetRoot);
  if (!res.ok) die(res.error);

  const hasDesc = res.descendants.length > 0 || hasRunningDescendants(id, targetRoot);
  if (!res.changed && !hasDesc) {
    process.stdout.write(`Job ${id} is not running (status: ${res.status}).\n`);
    return;
  }
  await waitForCancelTreeSettlement(id, targetRoot, res.changed);
  const note = res.changed
    ? `Canceled job ${id} (pid ${res.job.pid}).`
    : `Canceled running descendants of job ${id} (job status: ${res.status}).`;
  process.stdout.write(`${note}\n`);
}
