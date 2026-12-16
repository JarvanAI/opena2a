import { excerpt } from '../observation.mjs';

export const MAX_RECOVERED_DIAGNOSTICS = 5;
export const MAX_DIAGNOSTIC_BYTES = 256;

function exitMessage(displayName, exitCode, stderr) {
  const prefix = `${displayName} exited with code ${exitCode}`;
  return stderr.trim() ? `${prefix}: ${excerpt(stderr.trim(), 512).text}` : `${prefix}.`;
}

export function assertForegroundExitOk({
  displayName,
  exitCode,
  signal = null,
  stderr = '',
  fallbackMessage = null,
  native = null,
}) {
  if (signal) {
    throw Object.assign(new Error(`${displayName} terminated by signal ${signal}.`), { native });
  }
  if (typeof exitCode === 'number' && exitCode !== 0) {
    throw Object.assign(new Error(fallbackMessage || exitMessage(displayName, exitCode, stderr)), {
      native,
    });
  }
}

function buildOutcomeNative({
  target,
  exitCode,
  signal,
  extraNative,
  streamFailure,
  includeRecovered,
  diagnostics,
}) {
  const native = { target, exit_code: exitCode, ...extraNative };
  if (signal) native.signal = signal;
  if (streamFailure) native.stream_error = excerpt(streamFailure, 512).text;
  if (includeRecovered && diagnostics.length) native.recovered_stream_errors = [...diagnostics];
  return native;
}

export function createStreamOutcome({
  target,
  displayName,
  tracker,
  defaultFailureMessage = `${displayName} execution failed.`,
}) {
  let candidateReply = null;
  let finalReply = null;
  let confirmedCompletion = false;
  let terminalFailure = null;
  let genericFailure = false;
  let lastDiagnostic = null;
  let stderrTail = '';
  let usage = null;
  let conversationId = null;
  const diagnostics = [];

  function failure(ctx, exitCode, signal) {
    if (ctx.stopReason === 'canceled') return { reason: 'canceled' };
    if (ctx.streamError) return { reason: 'stream_error' };
    if (ctx.spawnError) return { reason: 'launch_error' };
    if (terminalFailure) return { reason: 'target_error', streamFailure: terminalFailure };
    // Timeout teardown takes precedence because taskkill /F and SIGTERM handlers can exit nonzero.
    if (ctx.stopReason === 'hard_timeout') {
      return confirmedCompletion && finalReply?.trim() ? null : { reason: 'hard_timeout' };
    }
    if (typeof exitCode === 'number' && exitCode !== 0) {
      const streamFailure = lastDiagnostic || exitMessage(displayName, exitCode, stderrTail);
      return { reason: 'target_error', streamFailure };
    }
    if (signal) {
      const streamFailure = lastDiagnostic
        ? `${displayName} terminated by signal ${signal}: ${lastDiagnostic}`
        : `${displayName} terminated by signal ${signal}.`;
      return { reason: 'target_error', streamFailure };
    }
    if (confirmedCompletion) return null;
    return lastDiagnostic
      ? { reason: 'target_error', streamFailure: lastDiagnostic }
      : { reason: 'missing_result' };
  }

  function finalize(exitOrCtx = null, extraNative = {}) {
    const ctx = exitOrCtx && typeof exitOrCtx === 'object' ? exitOrCtx : { exitCode: exitOrCtx };
    const { exitCode = null, signal = null } = ctx;
    const error = failure(ctx, exitCode, signal);
    const cleanupWarning = !error && ctx.stopReason === 'hard_timeout';
    const streamFailure = error?.streamFailure ?? null;
    const native = buildOutcomeNative({
      target,
      exitCode,
      signal,
      extraNative,
      streamFailure,
      includeRecovered: !error && !cleanupWarning && exitCode === 0,
      diagnostics,
    });
    const payload = error
      ? null
      : {
          response: finalReply ?? '',
          conversation_id: ctx.conversationId ?? conversationId,
          usage,
        };
    return {
      ok: !error,
      reason: error?.reason ?? null,
      cleanupWarning,
      confirmedCompletion,
      payload,
      streamFailure,
      native,
    };
  }

  return {
    setCandidateReply(text, { append = false } = {}) {
      if (typeof text === 'string') candidateReply = append ? (candidateReply ?? '') + text : text;
    },
    confirmCompletion({ reply, usage: nextUsage, conversationId: id } = {}) {
      if (nextUsage !== undefined) usage = nextUsage;
      if (id !== undefined) conversationId = id;
      if (terminalFailure) return;
      confirmedCompletion = true;
      finalReply = typeof reply === 'string' ? reply : candidateReply;
      return finalReply;
    },
    resetCompletion() {
      confirmedCompletion = false;
      finalReply = null;
      candidateReply = null;
    },
    recordDiagnostic(rawMessage, fallback = `${displayName} stream error.`) {
      const message = (typeof rawMessage === 'string' && rawMessage.trim()) || fallback;
      lastDiagnostic = excerpt(message, MAX_DIAGNOSTIC_BYTES).text;
      if (diagnostics.length < MAX_RECOVERED_DIAGNOSTICS && !diagnostics.includes(lastDiagnostic)) {
        diagnostics.push(lastDiagnostic);
      }
      tracker.warn(lastDiagnostic);
      if (confirmedCompletion && !terminalFailure) terminalFailure = message;
    },
    markTerminalFailure(rawMessage, fallback = defaultFailureMessage, { override = false } = {}) {
      const message = typeof rawMessage === 'string' && rawMessage.trim();
      if (!terminalFailure || ((genericFailure || override) && message)) {
        terminalFailure = message || lastDiagnostic || fallback;
        genericFailure = terminalFailure === fallback || terminalFailure === defaultFailureMessage;
      }
    },
    setUsage(value) {
      if (value) usage = value;
    },
    noteStderr(chunk) {
      stderrTail = excerpt(stderrTail + String(chunk ?? ''), 4096, true).text;
    },
    finalize,
  };
}
