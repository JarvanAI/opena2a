import fs from 'node:fs';
import { spawn } from 'node:child_process';
import { createParser, excerpt, boundSnapshot } from '../observation.mjs';
import { acquireStartupGate } from './startup-gate.mjs';
import { atomicJSON } from './state-lock.mjs';
import {
  compareProcessIdentity,
  isInspectionUnavailable,
  processTable,
  sameBornDomain,
  stopExecution,
  tree,
} from './process-tree.mjs';

export function createDescendantTracker(getChildPid, table = processTable) {
  let root = null;
  const tracked = new Map();
  const track = () => {
    const rows = table({ expectedBorn: root?.born });
    if (!rows?.length) return rows;
    const byPid = new Map(rows.map((row) => [row.pid, row]));
    if (!root) root = byPid.get(getChildPid()) || null;
    // Linux process tables use a single birth-time source per snapshot.
    if (!root || !sameBornDomain(rows[0].born, root.born)) return rows;
    for (const [pid, old] of tracked) {
      const current = byPid.get(pid);
      if (!current || compareProcessIdentity(current, old) === 'mismatch') tracked.delete(pid);
    }
    const leader = byPid.get(root.pid);
    const rootMatches = compareProcessIdentity(leader, root) === 'match';
    if (rootMatches) {
      for (const row of tree(root.pid, rows)) tracked.set(row.pid, row);
    }
    if (!leader || rootMatches) {
      for (const row of rows) {
        if (row.pid !== root.pid && row.group === root.pid) tracked.set(row.pid, row);
      }
    }
    return rows;
  };
  return {
    track,
    getRoot: () => root,
    getKnown: () => [...tracked.values()],
  };
}

async function drainChildStreams(child, closed, session, displayName) {
  let drainTimer;
  const drained = await Promise.race([
    closed.then(() => true),
    new Promise((resolve) => {
      drainTimer = setTimeout(() => resolve(false), 500);
    }),
  ]);
  clearTimeout(drainTimer);
  if (!drained) {
    session.warn(
      `${displayName} exited but inherited output pipes did not close; output drain was bounded.`
    );
    child.stdout.destroy();
    child.stderr.destroy();
  }
}

function buildMissingResultError({ driver, job, outcome, stdoutTail, stderr, native }) {
  let message =
    `${driver.id} did not return a parseable JSON result ` +
    `(exit ${outcome.exit}, signal ${outcome.killedSignal || 'none'}). ` +
    `stdout: see ${job.events_file}\nstderr: ${stderr || '(empty)'}`;
  if (/operation not permitted/i.test(stderr)) {
    message +=
      '\nThis looks like a harness command sandbox blocking the target CLI. ' +
      'Run unsandboxed or via the cospan MCP wrapper.';
  }
  return Object.assign(new Error(message), {
    reason: 'missing_result',
    diagnosticText: `${stdoutTail}\n${stderr}`,
    native,
  });
}

function evaluateFinalizedStream({
  driver,
  binary,
  job,
  session,
  finalized,
  outcome,
  spawnError,
  streamError,
  stdoutTail,
  stderr,
}) {
  const { reason, native } = finalized;
  if (reason === 'stream_error') throw Object.assign(streamError, { reason, native });

  let nextStderr = stderr;
  if (finalized.cleanupWarning) {
    const warning =
      'Worker hard execution limit reached after a response was received; ' +
      'delivering the response with a cleanup warning.';
    session.warn(warning);
    nextStderr = `${nextStderr}\n${warning}`.trim();
    process.stderr.write(`cospan warning: ${warning}\n`);
  } else if (reason === 'hard_timeout' || reason === 'canceled') {
    const msg =
      reason === 'hard_timeout' ? 'Worker hard execution limit reached.' : 'Execution canceled.';
    throw Object.assign(new Error(msg), { reason, native });
  }

  if (reason === 'launch_error') {
    const hint = spawnError.code === 'ENOENT' ? `\n${driver.installHint || ''}` : '';
    throw Object.assign(
      new Error(`failed to launch ${driver.id} (${binary}): ${spawnError.message}${hint}`),
      {
        reason,
        native,
      }
    );
  }
  if (reason === 'target_error') {
    throw Object.assign(new Error(finalized.streamFailure), {
      reason,
      diagnosticText: `${stdoutTail}\n${nextStderr}`,
      native,
    });
  }
  if (reason === 'missing_result') {
    throw buildMissingResultError({
      driver,
      job,
      outcome,
      stdoutTail,
      stderr: nextStderr,
      native,
    });
  }

  return {
    payload: finalized.payload,
    stderr: nextStderr,
    exit: outcome.exit ?? 1,
    observationWarnings: session.snapshot().warnings,
    native,
  };
}

function spawnTargetChild(binary, args, { cwd, env, stdinText, windowsVerbatimArguments = false }) {
  const child = spawn(binary, args, {
    cwd,
    env,
    detached: process.platform !== 'win32',
    windowsHide: true,
    windowsVerbatimArguments: Boolean(windowsVerbatimArguments),
    stdio: [stdinText !== null ? 'pipe' : 'ignore', 'pipe', 'pipe'],
  });
  if (stdinText !== null && child.stdin) {
    child.stdin.on('error', () => {});
    child.stdin.end(stdinText, 'utf8');
  }
  return child;
}

function createStreamLifecycle({ job, driver, session, procTracker, state }) {
  const publish = () => {
    state.lastPublish = Date.now();
    atomicJSON(
      job.progress_file,
      boundSnapshot({ job_id: job.id, target: driver.id, ...session.snapshot() })
    );
  };
  const cleanup = async (initialRows = null) => {
    if (
      !procTracker.getRoot() &&
      state.child?.exitCode === null &&
      state.child.signalCode === null
    ) {
      state.child.kill('SIGTERM');
    }
    let rows = initialRows;
    const table = (lookup) => {
      const first = rows;
      rows = null;
      return first || processTable(lookup);
    };
    await stopExecution(procTracker.getRoot(), procTracker.getKnown(), table);
    if (state.child?.exitCode === null && state.child.signalCode === null)
      state.child.kill('SIGKILL');
  };
  const stop = (why) => {
    if (why === 'canceled') state.reason = why;
    if (state.stopping) return;
    state.reason = why;
    clearInterval(state.trackingTimer);
    state.stopping = cleanup(procTracker.track());
  };
  const safely = (action) => {
    try {
      action();
    } catch (error) {
      state.streamError ||= error;
      stop('stream_error');
    }
  };
  return { publish, cleanup, stop, abort: () => stop('canceled'), safely };
}

function wireChildOutputPipes({
  child,
  rawFd,
  session,
  procTracker,
  state,
  publish,
  safely,
  onEvent = null,
}) {
  const parser = createParser((event) => {
    onEvent?.(event);
    if (session.acceptEvent(event) && state.child?.exitCode === null) procTracker.track();
    if (Date.now() - state.lastPublish >= 100) publish();
    else if (!state.publishTimer) {
      state.publishTimer = setTimeout(() => {
        state.publishTimer = null;
        safely(publish);
      }, 100);
    }
  }, session.warn);
  child.stdout.on('data', (chunk) =>
    safely(() => {
      fs.writeSync(rawFd, chunk);
      state.stdoutTail = excerpt(state.stdoutTail + chunk.toString('utf8'), 8192, true).text;
      parser.write(chunk);
    })
  );
  child.stderr.on('data', (chunk) =>
    safely(() => {
      process.stderr.write(chunk);
      session.writeStderr(chunk);
      state.stderr = excerpt(state.stderr + chunk.toString('utf8'), 8192, true).text;
    })
  );
  return parser;
}

function createStreamState() {
  return {
    exitCode: null,
    stderr: '',
    stdoutTail: '',
    lastPublish: 0,
    child: null,
    deadline: null,
    publishTimer: null,
    trackingTimer: null,
    stopping: null,
    reason: null,
    spawnError: null,
    streamError: null,
  };
}

function observeChildLifecycle(child, state) {
  const exited = new Promise((resolve) => {
    child.once('error', (error) => {
      state.spawnError = error;
      resolve({ exit: null, killedSignal: null });
    });
    child.once('exit', (exit, killedSignal) => resolve({ exit, killedSignal }));
  });
  const closed = new Promise((resolve) => child.once('close', resolve));
  return { exited, closed };
}

function startChildTracking(opts, ctx, rawFd, budget) {
  const { binary, args, stdinText = null, cwd, env = process.env, update, signal } = opts;
  const { state, procTracker, abort, stop } = ctx;
  state.child = spawnTargetChild(binary, args, {
    cwd,
    env,
    stdinText,
    windowsVerbatimArguments: opts.windowsVerbatimArguments,
  });
  const lifecycle = observeChildLifecycle(state.child, state);
  const parser = wireChildOutputPipes({ child: state.child, rawFd, ...ctx });
  procTracker.track();
  state.trackingTimer = setInterval(procTracker.track, process.platform === 'win32' ? 5000 : 1000);
  const startedAt = Date.now();
  const hardDeadline = startedAt + Math.max(0, budget);
  update({
    target_pid: state.child.pid,
    execution_started_at: new Date(startedAt).toISOString(),
    hard_deadline_at: new Date(hardDeadline).toISOString(),
  });
  signal.addEventListener('abort', abort, { once: true });
  if (signal.aborted) abort();
  state.deadline = setTimeout(() => stop('hard_timeout'), Math.max(0, hardDeadline - Date.now()));
  return { ...lifecycle, parser };
}

async function finishChildExecution(opts, ctx, { exited, closed, parser }) {
  const { driver, binary, job } = opts;
  const { state, session, procTracker, publish, cleanup, safely } = ctx;
  const outcome = await exited;
  state.exitCode = outcome.exit;
  clearTimeout(state.deadline);
  clearInterval(state.trackingTimer);
  if (!state.stopping) state.stopping = cleanup(procTracker.track());
  await state.stopping;
  await drainChildStreams(state.child, closed, session, driver.displayName);
  safely(() => parser.end());
  const finalized = session.finalize({
    exitCode: outcome.exit,
    signal: outcome.killedSignal,
    stopReason: state.reason,
    spawnError: state.spawnError,
    streamError: state.streamError,
  });
  clearTimeout(state.publishTimer);
  if (isInspectionUnavailable()) {
    session.warn(
      'Process-tree inspection unavailable; ' +
        'verify descendant cleanup from the original unsandboxed context.'
    );
  }
  try {
    return evaluateFinalizedStream({ ...state, driver, binary, job, session, finalized, outcome });
  } finally {
    publish();
  }
}

/**
 * Execute a target harness CLI in a detached process group, streaming NDJSON
 * events through `driver.createStreamSession` while tracking descendant PIDs.
 */
export async function runStreaming(opts) {
  const { driver, job, budget, signal, conversation, env = process.env } = opts;
  const rawFd = fs.openSync(job.events_file, 'a');
  const session = driver.createStreamSession({ onConversation: conversation });
  const state = createStreamState();
  const procTracker = createDescendantTracker(() => state.child?.pid);
  const life = createStreamLifecycle({ job, driver, session, procTracker, state });
  const ctx = { state, session, procTracker, ...life, onEvent: null };
  let gate = null;

  try {
    life.publish();
    if (driver.startupGate) {
      gate = await acquireStartupGate({
        target: driver.id,
        signal,
        env,
        onWarn: (msg) => {
          session.warn(msg);
          process.stderr.write(`cospan warning: ${msg}\n`);
          life.publish();
        },
      });
      if (signal.aborted) {
        throw Object.assign(new Error('Execution canceled.'), {
          reason: 'canceled',
          native: session.finalize({ exitCode: null, stopReason: 'canceled' }).native,
        });
      }
      if (gate.acquired) {
        ctx.onEvent = (event) => {
          if (driver.startupGate.isReady(event)) gate.release();
        };
      }
    }
    const { exited, closed, parser } = startChildTracking(opts, ctx, rawFd, budget);
    if (gate?.acquired) exited.finally(() => gate.release());
    return await finishChildExecution(opts, ctx, { exited, closed, parser });
  } catch (error) {
    if (!state.stopping && state.child?.pid) await life.cleanup();
    if (!error.native) {
      try {
        error.native = session.finalize(state.exitCode).native;
      } catch {}
    }
    throw error;
  } finally {
    gate?.release();
    clearInterval(state.trackingTimer);
    clearTimeout(state.deadline);
    clearTimeout(state.publishTimer);
    signal.removeEventListener('abort', life.abort);
    fs.closeSync(rawFd);
  }
}
