import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';

const TRANSIENT = ['EPERM', 'EBUSY', 'EACCES'];
const CONTENDED = ['EEXIST', 'ENOTEMPTY', ...TRANSIENT];
const OWNER_RE = /^owner-(\d+)-[a-f0-9-]+$/;
const SLEEP_BUF = new Int32Array(new SharedArrayBuffer(4));

const DEFAULT_HOLD_TIMEOUT_MS = 10_000;
const DEFAULT_STALE_LOCK_MS = 15_000;
const DEFAULT_WAIT_TIMEOUT_MS = 60_000;
const DEFAULT_POLL_MS = 50;

const pause = () => Atomics.wait(SLEEP_BUF, 0, 0, 10);

function pidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === 'EPERM';
  }
}

function parsePositiveMs(raw, fallback) {
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

export function isStartupGateEnabled(env = process.env, platform = process.platform) {
  if (env.COSPAN_STARTUP_GATE === '0') return false;
  if (env.COSPAN_STARTUP_GATE === '1') return true;
  return platform === 'darwin';
}

export function resolveStartupGateDir(env = process.env) {
  if (env.COSPAN_STARTUP_GATE_DIR) return env.COSPAN_STARTUP_GATE_DIR;
  const home = env.COSPAN_HOME || env.COSPAN_CONFIG_DIR || path.join(os.homedir(), '.cospan');
  return path.join(home, 'locks');
}

function isOwnerStale(lockDir, entry, staleMs) {
  const match = OWNER_RE.exec(entry);
  const holderPid = match ? Number(match[1]) : 0;
  if (holderPid > 1 && !pidAlive(holderPid)) return true;
  try {
    const stat = fs.statSync(path.join(lockDir, entry));
    return Date.now() - stat.mtimeMs > staleMs;
  } catch (error) {
    return error?.code === 'ENOENT';
  }
}

function reapStaleLock(lockDir, staleMs) {
  let entries;
  try {
    entries = fs.readdirSync(lockDir);
  } catch {
    return;
  }
  if (entries.length === 0) {
    try {
      fs.rmdirSync(lockDir);
    } catch {}
    return;
  }
  if (entries.length === 1 && isOwnerStale(lockDir, entries[0], staleMs)) {
    try {
      fs.unlinkSync(path.join(lockDir, entries[0]));
      fs.rmdirSync(lockDir);
    } catch {}
  }
}

function retryTransient(op, stopCodes) {
  for (let attempt = 0; attempt < 5; attempt++) {
    try {
      op();
      return;
    } catch (error) {
      if (stopCodes.includes(error.code) || !TRANSIENT.includes(error.code) || attempt === 4) {
        return;
      }
      pause();
    }
  }
}

function releaseLockDir(lockDir, owner) {
  retryTransient(() => fs.unlinkSync(path.join(lockDir, owner)), ['ENOENT']);
  retryTransient(() => fs.rmdirSync(lockDir), ['ENOENT', 'ENOTEMPTY']);
}

function createGateHandle(lockDir, owner, holdTimeoutMs) {
  let released = false;
  let holdTimer = null;
  const release = () => {
    if (released) return;
    released = true;
    clearTimeout(holdTimer);
    releaseLockDir(lockDir, owner);
  };
  holdTimer = setTimeout(release, holdTimeoutMs);
  holdTimer.unref?.();
  return { acquired: true, aborted: false, timedOut: false, release };
}

function createCandidateLock(lockDir) {
  const owner = `owner-${process.pid}-${randomUUID()}`;
  const candidate = `${lockDir}.${owner}`;
  fs.mkdirSync(candidate, { mode: 0o700 });
  fs.writeFileSync(path.join(candidate, owner), '');
  return { owner, candidate };
}

function resolveGateOptions(opts = {}) {
  const env = opts.env || process.env;
  const platform = opts.platform || process.platform;
  const holdTimeoutMs =
    opts.holdTimeoutMs ?? parsePositiveMs(env.COSPAN_STARTUP_GATE_HOLD_MS, DEFAULT_HOLD_TIMEOUT_MS);
  return {
    target: opts.target,
    signal: opts.signal || null,
    enabled: opts.enabled ?? isStartupGateEnabled(env, platform),
    lockRoot: opts.lockRoot || resolveStartupGateDir(env),
    holdTimeoutMs,
    staleMs: opts.staleMs ?? Math.max(DEFAULT_STALE_LOCK_MS, holdTimeoutMs + 5_000),
    waitTimeoutMs: opts.waitTimeoutMs ?? DEFAULT_WAIT_TIMEOUT_MS,
    pollMs: opts.pollMs ?? DEFAULT_POLL_MS,
    onWarn: opts.onWarn || null,
  };
}

function makeNoopGate(aborted = false, timedOut = false) {
  return { acquired: false, aborted, timedOut, release() {} };
}

function touchMarker(filePath) {
  const now = new Date();
  try {
    fs.utimesSync(filePath, now, now);
  } catch {}
}

async function waitForLockAcquire(cfg, lockDir, owner, candidate) {
  const deadline = Date.now() + cfg.waitTimeoutMs;
  const candidateMarker = path.join(candidate, owner);
  const delayOpts = cfg.signal ? { signal: cfg.signal } : undefined;
  while (!cfg.signal?.aborted) {
    try {
      fs.renameSync(candidate, lockDir);
      return createGateHandle(lockDir, owner, cfg.holdTimeoutMs);
    } catch (error) {
      if (!CONTENDED.includes(error.code)) {
        cfg.onWarn?.(
          `Startup gate error for ${cfg.target} (${error.code || error.message}); continuing.`
        );
        return makeNoopGate();
      }
    }
    reapStaleLock(lockDir, cfg.staleMs);
    if (Date.now() >= deadline) {
      cfg.onWarn?.(
        `Startup gate wait timed out for ${cfg.target}; continuing without serialization.`
      );
      return makeNoopGate(false, true);
    }
    await delay(cfg.pollMs, undefined, delayOpts).catch(() => {});
    if (!cfg.signal?.aborted) touchMarker(candidateMarker);
  }
  return makeNoopGate(true, false);
}

/**
 * Serialize target CLI launches until startup/auth settles (e.g. `agy` `init`),
 * preventing concurrent macOS Keychain refresh races. Fails open if the lock
 * directory is unavailable or wait budget expires; aborts promptly on `signal`.
 */
export async function acquireStartupGate(opts = {}) {
  const cfg = resolveGateOptions(opts);
  if (!cfg.enabled || !cfg.target || cfg.signal?.aborted) {
    return makeNoopGate(Boolean(cfg.signal?.aborted));
  }

  const safeTarget = String(cfg.target).replace(/[^a-z0-9_-]/gi, '_');
  const lockDir = path.join(cfg.lockRoot, `start-${safeTarget}.lock`);
  let owner;
  let candidate;
  try {
    fs.mkdirSync(cfg.lockRoot, { recursive: true, mode: 0o700 });
    ({ owner, candidate } = createCandidateLock(lockDir));
  } catch (error) {
    cfg.onWarn?.(
      `Startup gate unavailable for ${cfg.target} (${error.code || error.message}); continuing.`
    );
    return makeNoopGate();
  }

  try {
    return await waitForLockAcquire(cfg, lockDir, owner, candidate);
  } finally {
    try {
      fs.rmSync(candidate, { recursive: true, force: true, maxRetries: 5, retryDelay: 20 });
    } catch {}
  }
}
