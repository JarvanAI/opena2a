export const MAX_INLINE_BYTES = 512 * 1024;
export const MAX_BACKGROUND_TIMEOUT = '120m';
export const DEFAULT_FLOW_TIMEOUT = MAX_BACKGROUND_TIMEOUT;
export const MAX_RETAINED_JOBS = 50;
export const DEFAULT_SEND_TIMEOUT = '60m';
export const DEFAULT_ASK_TIMEOUT = '2m';
export const DEFAULT_WAIT_TIMEOUT = '100s';

export const JOB_EXIT_CODES = {
  done: 0,
  running: 2,
  error: 3,
  crashed: 3,
  canceled: 4,
  attention: 5,
};

export function die(msg, code = 1) {
  throw Object.assign(new Error(msg), { exitCode: code });
}

const DURATION_UNITS_MS = {
  ms: 1,
  s: 1000,
  m: 60 * 1000,
  h: 3600 * 1000,
};

export function durationToMs(raw) {
  if (typeof raw === 'number' && Number.isFinite(raw)) return raw;
  if (typeof raw !== 'string' || !raw.trim()) return NaN;
  const m = /^(\d+(?:\.\d+)?)\s*(ms|s|m|h)?$/i.exec(raw.trim());
  if (!m) return NaN;
  const unit = (m[2] || 's').toLowerCase();
  return Math.round(Number(m[1]) * DURATION_UNITS_MS[unit]);
}

export const MAX_BACKGROUND_MS = durationToMs(MAX_BACKGROUND_TIMEOUT);

export function parseValidSendTimeout(rawTimeout, fallback = DEFAULT_SEND_TIMEOUT) {
  const timeout = rawTimeout === undefined || rawTimeout === null ? fallback : rawTimeout;
  const ms = durationToMs(timeout);
  if (!Number.isFinite(ms) || ms <= 0) {
    throw new Error(`invalid timeout "${timeout}" (examples: 10m, 60m, 300s)`);
  }
  if (ms > MAX_BACKGROUND_MS) {
    throw new Error(`timeout "${timeout}" exceeds maximum ${MAX_BACKGROUND_TIMEOUT} ceiling`);
  }
  return typeof timeout === 'number' ? `${timeout}ms` : String(timeout).trim();
}
