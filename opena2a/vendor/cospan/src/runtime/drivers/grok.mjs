import { createActivityTracker, excerpt } from '../observation.mjs';
import { createSessionCapturer, resolveDriverModelAndEffort, parseJsonStdout } from './shared.mjs';
import { createStreamOutcome, assertForegroundExitOk } from './stream-outcome.mjs';

const FILE_MUTATION_TOOL_RE =
  /^(?:write|write_file|edit|edit_file|search_replace|hashline_edit|strreplace|multiedit|notebookedit|editnotebook|patch|delete)$/i;
const FILE_MUTATION_KINDS = new Set(['edit', 'delete', 'move']);
const READONLY_DISALLOWED_TOOLS = 'search_replace,task';
const READONLY_BASH_DENY_FLAGS = ['--deny', 'Bash(mkdir*)', '--deny', 'Bash(touch*)'];

export function resolveGrokModelAndEffort(options = {}) {
  return resolveDriverModelAndEffort({
    ...options,
    targetId: 'grok',
    defaultSendModel: 'inherit',
    defaultSendEffort: 'high',
    defaultAskEffort: 'low',
  });
}

function buildGrokPermissionFlags({ readonly, permissions }) {
  // Deliberate boundary: unrestricted --readonly uses dontAsk + explicit tool/bash denies
  // (with cospan's gitPorcelain delta as outer net); --sandbox is scoped to --restricted
  // because upstream Grok sandbox enforcement varies by OS (e.g. warning-only on Windows).
  const restricted = permissions === 'restricted';
  if (readonly) {
    return [
      '--permission-mode',
      'dontAsk',
      ...(restricted ? ['--sandbox', 'read-only'] : []),
      '--disallowed-tools',
      READONLY_DISALLOWED_TOOLS,
      ...READONLY_BASH_DENY_FLAGS,
    ];
  }
  return restricted
    ? ['--permission-mode', 'acceptEdits', '--sandbox', 'workspace']
    : ['--always-approve'];
}

function hasExplicitGrokError(obj) {
  if (!obj || typeof obj !== 'object') return false;
  if (typeof obj.error === 'string') return obj.error.trim().length > 0;
  return Boolean(obj.error);
}

function extractGrokErrorMessage(obj, fallback = 'Grok Build execution failed.') {
  if (!obj || typeof obj !== 'object') return fallback;
  const rawCandidates = [
    obj.error,
    obj.error?.message,
    obj.error?.detail,
    obj.message,
    ...(obj.type === 'error' ? [obj.data] : []),
  ];
  for (const raw of rawCandidates) {
    const text = typeof raw === 'string' ? raw.trim() : '';
    if (text) return text;
  }
  if (obj.error && typeof obj.error === 'object') {
    try {
      const serialized = JSON.stringify(obj.error);
      if (serialized && serialized !== '{}') return serialized;
    } catch {}
  }
  return fallback;
}

function extractGrokTerminalError(obj, { requireStopReason = false } = {}) {
  if (!obj || typeof obj !== 'object') return null;
  if (
    obj.type === 'error' ||
    obj.is_error === true ||
    obj.isError === true ||
    hasExplicitGrokError(obj)
  ) {
    return extractGrokErrorMessage(obj);
  }
  if (typeof obj.stopReason === 'string' && obj.stopReason !== 'end_turn') {
    return extractGrokErrorMessage(
      obj,
      `Grok Build turn did not complete normally (stopReason=${obj.stopReason}).`
    );
  }
  if (requireStopReason && obj.stopReason !== 'end_turn') {
    const reason = obj.stopReason ?? 'missing';
    return extractGrokErrorMessage(
      obj,
      `Grok Build turn ended without end_turn stopReason (${reason}).`
    );
  }
  return null;
}

function grokResultMetadata(event) {
  return typeof event?.stopReason === 'string'
    ? { stop_reason: excerpt(event.stopReason, 128).text }
    : {};
}

function isGrokFileMutation(toolName, kind) {
  return (
    FILE_MUTATION_KINDS.has(String(kind || '').toLowerCase()) ||
    FILE_MUTATION_TOOL_RE.test(toolName || '')
  );
}

function extractGrokTouchedFiles(toolName, input, kind) {
  if (!isGrokFileMutation(toolName, kind) || !input || typeof input !== 'object') return [];
  const candidate = input.file_path || input.path || input.filePath || input.target_file;
  return typeof candidate === 'string' && candidate ? [candidate] : [];
}

function extractGrokLocationFiles(toolName, event, kind) {
  if (!isGrokFileMutation(toolName, kind) || !Array.isArray(event?.locations)) return [];
  return event.locations.map((loc) => loc?.path).filter((p) => typeof p === 'string' && p);
}

function pickGrokToolOutput(event) {
  if (event.rawOutput !== undefined) return event.rawOutput;
  if (event.error !== undefined) return event.error;
  if (event.output !== undefined) return event.output;
  const content = event.content;
  if (typeof content === 'string') return content.length > 0 ? content : undefined;
  if (Array.isArray(content)) return content.length > 0 ? content : undefined;
  return content && typeof content === 'object' ? content : undefined;
}

function resolveGrokUpdateStatus(event) {
  const raw = String(event?.status || '').toLowerCase();
  if (
    raw === 'failed' ||
    raw === 'error' ||
    raw === 'cancelled' ||
    raw === 'canceled' ||
    event?.isError === true ||
    event?.is_error === true ||
    hasExplicitGrokError(event)
  ) {
    return 'error';
  }
  if (raw === 'completed' || raw === 'done') return 'done';
  return 'running';
}

function projectGrokToolCall(event, ctx) {
  const id = event?.toolCallId || event?.id || `grok_tool_${++ctx.toolSeq}`;
  const name = event.toolName || event.name || event.tool || event.title || 'tool';
  const input = event.rawInput ?? event.input ?? event.arguments ?? event.args;
  const touchedFiles = [
    ...new Set([
      ...extractGrokTouchedFiles(name, input, event.kind),
      ...extractGrokLocationFiles(name, event, event.kind),
    ]),
  ];
  ctx.toolNames.set(id, name);
  if (event.kind) ctx.toolKinds.set(id, event.kind);
  ctx.tracker.upsertActivity({
    key: id,
    tool: name,
    status: 'running',
    input,
    touchedFiles,
  });
}

function projectGrokToolUpdate(event, ctx) {
  const id = event?.toolCallId || event?.id || 'tool_result';
  const name =
    event.toolName || event.name || event.tool || ctx.toolNames.get(id) || event.title || 'tool';
  const kind = event.kind || ctx.toolKinds.get(id);
  const touchedFiles = extractGrokLocationFiles(name, event, kind);
  const output = pickGrokToolOutput(event);
  ctx.tracker.upsertActivity({
    key: id,
    tool: name,
    status: resolveGrokUpdateStatus(event),
    ...(output !== undefined ? { output } : {}),
    ...(touchedFiles.length ? { touchedFiles } : {}),
  });
}

function applyGrokTextEvent(event, state) {
  const chunk =
    typeof event.data === 'string'
      ? event.data
      : typeof event.text === 'string'
        ? event.text
        : null;
  if (chunk === null) return;
  state.outcome.setCandidateReply(chunk, { append: true });
  state.tracker.updateText({
    key: `${state.session.id || 'grok'}:text`,
    text: chunk,
    delta: true,
  });
}

function applyGrokEndEvent(event, state) {
  state.endEvent = event;
  const error = extractGrokTerminalError(event, { requireStopReason: true });
  if (error) {
    state.outcome.markTerminalFailure(error);
    return;
  }
  const text = state.outcome.confirmCompletion({
    reply: event.text || undefined,
    usage: event.usage,
    conversationId: state.session.id,
  });
  if (text === undefined) return;
  state.tracker.updateText({
    key: `${state.session.id || 'grok'}:final`,
    text,
    status: 'done',
  });
}

function dispatchGrokStreamEvent(event, state) {
  const type = event?.type;
  if (type === 'text') applyGrokTextEvent(event, state);
  else if (type === 'usage') state.outcome.setUsage(event.usage);
  else if (type === 'tool_call') projectGrokToolCall(event, state);
  else if (type === 'tool_call_update') projectGrokToolUpdate(event, state);
  else if (type === 'end') {
    applyGrokEndEvent(event, state);
    return true;
  } else if (type === 'error') {
    state.outcome.markTerminalFailure(extractGrokErrorMessage(event, ''), 'Grok stream error.');
    return true;
  }
  return false;
}

export const grokDriver = {
  id: 'grok',
  displayName: 'xAI Grok Build CLI',
  installHint:
    'Grok Build CLI (`grok`) was not found. Install from https://x.ai/cli and verify with ' +
    '`grok --version`.',

  humanResumeCommand(conversationId) {
    return conversationId ? `grok --resume ${conversationId}` : null;
  },

  resolveConfig({ kind = 'send', model, effort, config } = {}) {
    return resolveGrokModelAndEffort({ kind, model, effort, config });
  },

  buildInvocation({
    kind = 'send',
    prompt,
    model = null,
    effort = null,
    workspace,
    readonly = false,
    permissions = 'unrestricted',
    conversationId = null,
  }) {
    const effectiveReadonly = kind === 'ask' || Boolean(readonly);
    const format = kind === 'ask' ? 'json' : 'streaming-json';
    const resumeFlags = kind !== 'ask' && conversationId ? ['--resume', conversationId] : [];
    const permFlags = buildGrokPermissionFlags({ readonly: effectiveReadonly, permissions });
    const modelFlags = [
      ...(model ? ['-m', model] : []),
      ...(effort ? ['--reasoning-effort', effort] : []),
    ];

    // `--add-dir` is intentionally omitted (Grok daemon sessions reject additionalDirectories).
    // `-p [<PROMPT>]` must appear last so clap does not swallow subsequent flags as prompt text.
    const args = [
      '--output-format',
      format,
      '--cwd',
      workspace,
      ...resumeFlags,
      ...permFlags,
      ...modelFlags,
      '-p',
    ];
    return { args, stdinText: prompt, cwd: workspace };
  },

  parseForegroundOutput({ stdout, stderr, exitCode, signal = null }) {
    const parsed = parseJsonStdout(stdout);
    const native = {
      target: 'grok',
      exit_code: exitCode,
      ...(signal ? { signal } : {}),
      ...grokResultMetadata(parsed),
    };
    const error = extractGrokTerminalError(parsed, { requireStopReason: exitCode === 0 });
    if (error) {
      throw Object.assign(new Error(error), {
        native: { ...native, stream_error: excerpt(error, 512).text },
      });
    }
    assertForegroundExitOk({
      displayName: 'Grok Build',
      exitCode,
      signal,
      stderr,
      native,
      fallbackMessage: extractGrokErrorMessage(parsed, null),
    });
    if (!parsed) {
      const detail = (stderr || stdout || '').trim();
      throw Object.assign(
        new Error(`grok ask did not return parseable JSON (exit ${exitCode}): ${detail}`),
        { native }
      );
    }
    return {
      response: typeof parsed.text === 'string' ? parsed.text : '',
      conversationId: parsed.sessionId || parsed.session_id || null,
      usage: parsed.usage || null,
      native,
    };
  },

  createStreamSession({ onConversation = () => {} } = {}) {
    const tracker = createActivityTracker();
    const state = {
      tracker,
      toolNames: new Map(),
      toolKinds: new Map(),
      toolSeq: 0,
      session: createSessionCapturer(onConversation),
      outcome: createStreamOutcome({ target: 'grok', displayName: 'Grok Build', tracker }),
      endEvent: null,
    };

    return {
      warn: tracker.warn,
      snapshot: tracker.snapshot,
      writeStderr: state.outcome.noteStderr,
      acceptEvent(event) {
        tracker.touch();
        state.session.capture(event?.sessionId || event?.session_id);
        return dispatchGrokStreamEvent(event, state);
      },
      finalize(exitOrCtx) {
        return state.outcome.finalize(exitOrCtx, grokResultMetadata(state.endEvent));
      },
    };
  },
};
