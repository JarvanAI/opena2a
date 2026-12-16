import fs from 'node:fs';
import { spawn } from 'node:child_process';
import { getDriver } from '../runtime/drivers/index.mjs';
import { buildSpawnCommand, resolveTargetBinary } from '../runtime/targets/registry.mjs';
import { loadEffectiveConfig, resolveEffectivePermissions } from '../runtime/targets/config.mjs';
import { DEFAULT_ASK_TIMEOUT, die, durationToMs } from '../runtime/jobs/contract.mjs';
import {
  pickExplicitPermission,
  readTaskPrompt,
  validatePermissionsFlags,
  validateSendTimeout,
} from './args.mjs';
import { liveJobStatus, loadState, repoRoot, resolveJob } from '../runtime/jobs/store.mjs';
import { launchDetachedJob } from '../runtime/jobs/worker.mjs';
import { processTable, stopExecution } from '../runtime/jobs/process-tree.mjs';
import { consumeCachedUpdateNotice, triggerBackgroundUpdateCheck } from './update-check.mjs';
import { waitForSingleJob } from './lifecycle.mjs';

const WAIT_TEARDOWN_GRACE_MS = 30_000;
const ASK_MAX_BUFFER_BYTES = 32 * 1024 * 1024;
const ASK_PIPE_DRAIN_MS = 500;
const ASK_TIMEOUT_GRACE_MS = 15_000;
const MAX_TIMEOUT_MS = 2_147_483_647;

function validateWaitFlags(opts) {
  if (opts.wait && opts.json) {
    die('cannot combine `--wait` and `--json`');
  }
}

async function waitForLaunchedJob(record, { root, timeout, detail }) {
  process.stderr.write(`[cospan] job ${record.id} started (${detail})\n`);
  // Keep the command alive past the worker's hard timeout so hard_timeout -> attention (exit 5)
  // finishes recording before the command exits (prevents Windows Job Object premature reaping).
  const budget = durationToMs(timeout) + WAIT_TEARDOWN_GRACE_MS;
  return waitForSingleJob(record.id, { root, budget, cancelOnSignal: true });
}

function maybeEmitUpdateNotice(config) {
  triggerBackgroundUpdateCheck({ config });
  const notice = consumeCachedUpdateNotice({ config });
  if (notice) process.stderr.write(`${notice}\n`);
}

export async function cmdSend(opts) {
  if (!opts.to) die('`send` requires `--to <agy|codex|claude|dsh|grok>`');
  validatePermissionsFlags(opts);
  validateWaitFlags(opts);
  const prompt = readTaskPrompt(opts);
  const timeout = validateSendTimeout(opts.timeout);
  const root = repoRoot(process.cwd());
  const { config } = loadEffectiveConfig({ workspaceRoot: root, explicitConfigPath: opts.config });
  const permissions = resolveEffectivePermissions(config, String(opts.to).toLowerCase(), {
    restricted: Boolean(opts.restricted),
    unrestricted: Boolean(opts.unrestricted),
  });
  maybeEmitUpdateNotice(config);
  const record = launchDetachedJob({
    target: opts.to,
    prompt,
    readonly: Boolean(opts.readonly),
    permissions,
    explicitConfigPath: opts.config,
    raw: Boolean(opts.raw),
    model: opts.model,
    effort: opts.effort,
    timeout,
    cwd: process.cwd(),
  });

  const access = record.readonly ? 'readonly' : 'writable';
  const summary =
    `target=${record.target}, access=${access}, permissions=${record.permissions}, ` +
    `model=${record.model || 'default'}` +
    (record.effort ? `, effort=${record.effort}` : '');

  if (opts.wait) {
    return waitForLaunchedJob(record, { root, timeout, detail: summary });
  }

  if (opts.json) {
    process.stdout.write(
      JSON.stringify({
        job_id: record.id,
        target: record.target,
        status: record.status,
        readonly: record.readonly,
        permissions: record.permissions,
        model: record.model,
        effort: record.effort,
        timeout: record.timeout,
        started_at: record.started_at,
      }) + '\n'
    );
    return;
  }

  process.stdout.write(
    `Job ${record.id} started (${summary}).\nCollect with: cospan wait ${record.id}\n`
  );
}

function destroyChildPipes(child) {
  child.stdin?.destroy();
  child.stdout?.destroy();
  child.stderr?.destroy();
}

function scheduleDeadline(delayMs, onExpire) {
  const deadlineMs = Date.now() + Math.max(0, delayMs);
  let timer = null;
  let canceled = false;
  const arm = () => {
    if (canceled) return;
    const remaining = deadlineMs - Date.now();
    if (remaining <= 0) {
      onExpire();
      return;
    }
    timer = setTimeout(arm, Math.min(remaining, MAX_TIMEOUT_MS));
  };
  timer = setTimeout(arm, Math.min(Math.max(0, delayMs), MAX_TIMEOUT_MS));
  return () => {
    canceled = true;
    clearTimeout(timer);
  };
}

async function stopForegroundTree(child, killSignal, initialRows = null) {
  let rows = initialRows;
  const root = rows?.find((row) => row.pid === child.pid) || null;
  if (root) {
    await stopExecution(root, [], () => {
      const first = rows;
      rows = null;
      return first || processTable();
    });
  }
  if (child.exitCode === null && child.signalCode === null) {
    try {
      child.kill(killSignal);
    } catch {}
    child.unref();
  }
}

function runForegroundChild(spawnCmd, { cwd, stdinText, driverId, timeout, timeoutMs }) {
  return new Promise((resolve) => {
    const hasStdin = stdinText !== null && stdinText !== undefined;
    let child;
    try {
      child = spawn(spawnCmd.cmd, spawnCmd.args, {
        cwd,
        stdio: [hasStdin ? 'pipe' : 'ignore', 'pipe', 'pipe'],
        windowsHide: true,
        windowsVerbatimArguments: Boolean(spawnCmd.windowsVerbatimArguments),
      });
    } catch (err) {
      resolve({ failure: { message: `failed to launch ${driverId}: ${err.message}`, code: 1 } });
      return;
    }

    const stdoutChunks = [];
    const stderrChunks = [];
    let totalBytes = 0;
    let settled = false;
    let exitCode = null;
    let exitSignal = null;
    let stdinError = null;
    let stdinFinished = !hasStdin;
    let cancelExecTimer = () => {};
    let drainTimer = null;

    const cleanup = () => {
      cancelExecTimer();
      clearTimeout(drainTimer);
      process.removeListener('SIGTERM', onSigterm);
    };

    const fail = async (message, code = 1, { killSignal = 'SIGKILL' } = {}) => {
      if (settled) return;
      settled = true;
      cleanup();
      const alive = Boolean(
        killSignal && child.pid && child.exitCode === null && child.signalCode === null
      );
      const initialRows = alive ? processTable() : null;
      destroyChildPipes(child);
      if (alive) await stopForegroundTree(child, killSignal, initialRows);
      resolve({ failure: { message, code } });
    };

    const complete = (code, signal) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve({
        stdout: Buffer.concat(stdoutChunks).toString('utf8'),
        stderr: Buffer.concat(stderrChunks).toString('utf8'),
        exitCode: code,
        signal: signal ?? null,
        stdinError,
        stdinFinished: stdinFinished || Boolean(child.stdin?.writableFinished),
      });
    };

    const onSigterm = () => fail('ask interrupted by SIGTERM', 143, { killSignal: 'SIGTERM' });

    const onChunk = (chunks, chunk) => {
      if (settled) return;
      totalBytes += chunk.length;
      if (totalBytes > ASK_MAX_BUFFER_BYTES) {
        fail(`ask output exceeded maxBuffer (${ASK_MAX_BUFFER_BYTES} bytes)`);
        return;
      }
      chunks.push(chunk);
    };

    child.once('error', (err) => {
      fail(`failed to launch ${driverId}: ${err.message}`, 1, { killSignal: null });
    });

    child.once('exit', (code, signal) => {
      if (settled) return;
      exitCode = code;
      exitSignal = signal;
      cancelExecTimer();
      drainTimer = setTimeout(() => {
        if (settled) return;
        complete(exitCode, exitSignal);
        destroyChildPipes(child);
      }, ASK_PIPE_DRAIN_MS);
    });

    child.once('close', (code, signal) => {
      complete(code ?? exitCode, signal ?? exitSignal);
    });

    child.stdout.on('data', (chunk) => onChunk(stdoutChunks, chunk));
    child.stderr.on('data', (chunk) => onChunk(stderrChunks, chunk));
    child.stdout.on('error', (err) => fail(`ask stdout error: ${err.message}`));
    child.stderr.on('error', (err) => fail(`ask stderr error: ${err.message}`));

    if (hasStdin && child.stdin) {
      child.stdin.once('finish', () => {
        stdinFinished = true;
      });
      child.stdin.on('error', (err) => {
        stdinError ||= err;
      });
      child.stdin.end(stdinText, 'utf8');
    }

    process.on('SIGTERM', onSigterm);
    cancelExecTimer = scheduleDeadline(timeoutMs + ASK_TIMEOUT_GRACE_MS, () => {
      fail(`ask timed out after ${timeout}`);
    });
  });
}

async function executeForegroundAsk(driver, binary, inv, workspace, timeout, timeoutMs) {
  const spawnCmd = buildSpawnCommand(binary, inv.args);
  const res = await runForegroundChild(spawnCmd, {
    cwd: inv.cwd || workspace,
    stdinText: inv.stdinText,
    driverId: driver.id,
    timeout,
    timeoutMs,
  });
  if (res.failure) die(res.failure.message, res.failure.code);
  let parsed;
  try {
    parsed = driver.parseForegroundOutput({
      stdout: res.stdout,
      stderr: res.stderr,
      exitCode: res.exitCode,
      signal: res.signal,
    });
  } catch (err) {
    die(err.message);
  }
  if (res.stdinError || !res.stdinFinished) {
    const detail = res.stdinError
      ? res.stdinError.message
      : 'stdin did not finish writing before exit';
    die(`failed to write prompt to ${driver.id}: ${detail}`);
  }
  return parsed;
}

export async function cmdAsk(opts) {
  if (!opts.to) die('`ask` requires `--to <agy|codex|claude|dsh|grok>`');
  validatePermissionsFlags(opts);
  const driver = getDriver(opts.to);
  const binary = resolveTargetBinary(driver.id);
  if (!binary) {
    const hint = driver.installHint || '';
    die(`target CLI "${driver.id}" is not installed or not found on PATH.\n${hint}`);
  }
  const prompt = readTaskPrompt(opts);
  const timeout = opts.timeout || DEFAULT_ASK_TIMEOUT;
  const timeoutMs = durationToMs(timeout);
  if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) die(`invalid --timeout "${timeout}"`);

  const workspace = repoRoot(process.cwd());
  const { config } = loadEffectiveConfig({
    workspaceRoot: workspace,
    explicitConfigPath: opts.config,
  });
  const permissions = resolveEffectivePermissions(config, driver.id, {
    restricted: Boolean(opts.restricted),
    unrestricted: Boolean(opts.unrestricted),
  });
  const resolvedCfg = driver.resolveConfig({
    kind: 'ask',
    model: opts.model,
    effort: opts.effort,
    config,
  });
  const inv = driver.buildInvocation({
    kind: 'ask',
    prompt,
    model: resolvedCfg.model,
    effort: resolvedCfg.effort,
    timeout,
    workspace,
    readonly: true,
    permissions,
  });

  const t0 = Date.now();
  const parsed = await executeForegroundAsk(driver, binary, inv, workspace, timeout, timeoutMs);
  const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
  maybeEmitUpdateNotice(config);
  process.stderr.write(
    `[cospan] ask target=${driver.id} model=${resolvedCfg.model || 'default'}` +
      (resolvedCfg.effort ? ` effort=${resolvedCfg.effort}` : '') +
      ` permissions=${permissions} duration=${elapsed}s\n`
  );
  process.stdout.write((parsed.response || '').trimEnd() + '\n');
}

function resolveContinuationSourceJob(opts, root) {
  if (!opts.last) {
    const prevId = opts.id || opts._[0];
    if (!prevId) die('`continue` requires `--id <job-id>` or `--last`');
    return resolveJob(prevId, root);
  }
  const targetFilter = opts.to ? String(opts.to).toLowerCase() : null;
  const jobs = loadState(root).jobs || [];
  const prev = [...jobs]
    .reverse()
    .find(
      (j) =>
        liveJobStatus(j) !== 'running' &&
        j.conversation_id &&
        (!targetFilter || j.target === targetFilter)
    );
  if (!prev) {
    die(
      opts.to
        ? `no previous resumable "${opts.to}" job found in this workspace`
        : 'no previous resumable cospan job found in this workspace'
    );
  }
  return { job: prev, root };
}

function resolveExistingJobCwd(job, fallbackRoot, explicitCwd = null) {
  const targetCwd = explicitCwd || job.cwd || fallbackRoot || process.cwd();
  if (!fs.existsSync(targetCwd)) {
    die(`recorded working directory "${targetCwd}" for job ${job.id} no longer exists`);
  }
  return targetCwd;
}

export async function cmdContinue(opts) {
  validatePermissionsFlags(opts);
  validateWaitFlags(opts);
  const root = repoRoot();
  const { job: prev, root: jobRoot } = resolveContinuationSourceJob(opts, root);
  if (liveJobStatus(prev) === 'running') {
    die(`job ${prev.id} is still running — wait for it or cancel it before continuing`);
  }
  if (!prev.conversation_id) {
    die(
      `job ${prev.id} has no recorded session/conversation ID to continue ` +
        `(use \`restart ${prev.id}\` instead)`
    );
  }
  const targetCwd = resolveExistingJobCwd(prev, jobRoot);
  const prompt = readTaskPrompt(opts);
  const timeout = validateSendTimeout(opts.timeout || prev.timeout);
  const { config } = loadEffectiveConfig({
    workspaceRoot: jobRoot,
    explicitConfigPath: opts.config,
  });
  maybeEmitUpdateNotice(config);
  const record = launchDetachedJob({
    target: prev.target,
    prompt,
    readonly: opts.readonly !== undefined ? Boolean(opts.readonly) : Boolean(prev.readonly),
    permissions: pickExplicitPermission(opts, prev.permissions || null),
    explicitConfigPath: opts.config,
    raw: opts.raw !== undefined ? Boolean(opts.raw) : Boolean(prev.raw),
    model: opts.model,
    effort: opts.effort,
    prior: prev,
    timeout,
    conversationId: prev.conversation_id,
    continuedFrom: prev.id,
    cwd: targetCwd,
  });

  const detail = `continuing ${prev.id} on ${record.target}, session=${record.conversation_id}`;
  if (opts.wait) {
    return waitForLaunchedJob(record, { root: repoRoot(targetCwd), timeout, detail });
  }

  if (opts.json) {
    process.stdout.write(
      JSON.stringify({
        job_id: record.id,
        continued_from: prev.id,
        conversation_id: record.conversation_id,
        target: record.target,
        status: record.status,
        readonly: record.readonly,
        permissions: record.permissions,
        model: record.model,
        effort: record.effort,
      }) + '\n'
    );
    return;
  }

  process.stdout.write(
    `Job ${record.id} started (${detail}).\nCollect with: cospan wait ${record.id}\n`
  );
}

export async function cmdRestart(opts) {
  validatePermissionsFlags(opts);
  validateWaitFlags(opts);
  const prevId = opts._[0] || opts.id;
  if (!prevId) die('`restart` requires `<job-id>`');
  const root = repoRoot();
  const { job: prev, root: jobRoot } = resolveJob(prevId, root);
  if (prev.target === 'flow') {
    const rawTarget = String(prev.flow_specifier || prev.model || '<flow-name>');
    const flowTarget = /\s/u.test(rawTarget) ? JSON.stringify(rawTarget) : rawTarget;
    die(
      `cannot \`restart\` flow job ${prev.id}; ` +
        `rerun with \`cospan flow ${flowTarget} --prompt "..."\``
    );
  }
  if (liveJobStatus(prev) === 'running') {
    die(`job ${prev.id} is still running — cancel it before restarting`);
  }
  if (!prev.spec_file || !fs.existsSync(prev.spec_file)) {
    die(`job ${prev.id} has no stored spec_file to restart`);
  }
  const spec = JSON.parse(fs.readFileSync(prev.spec_file, 'utf8'));
  const targetCwd = resolveExistingJobCwd(prev, jobRoot, spec.cwd);
  const timeout = validateSendTimeout(opts.timeout || spec.timeout);
  const record = launchDetachedJob({
    target: spec.target,
    prompt: spec.prompt,
    readonly: spec.readonly,
    permissions: pickExplicitPermission(opts, spec.permissions || null),
    explicitConfigPath: opts.config,
    raw: spec.raw,
    model: opts.model,
    effort: opts.effort,
    prior: spec,
    timeout,
    restartedFrom: prev.id,
    cwd: targetCwd,
  });
  if (opts.wait) {
    return waitForLaunchedJob(record, {
      root: repoRoot(targetCwd),
      timeout,
      detail: `restarted ${prev.id} on ${record.target}`,
    });
  }
  process.stdout.write(
    `Restarted ${prev.id} as new job ${record.id} (${record.target}).\n` +
      `Collect with: cospan wait ${record.id}\n`
  );
}
