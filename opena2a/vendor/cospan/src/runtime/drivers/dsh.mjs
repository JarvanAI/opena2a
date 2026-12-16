import { createStreamOutcome } from './stream-outcome.mjs';
import { createSessionCapturer, replayForegroundNdjson } from './shared.mjs';
import { createActivityTracker } from '../observation.mjs';
import { resolveDshModelAndEffort, writeDshModelPatchFile } from './dsh-protocol.mjs';

export { resolveDshModelAndEffort, writeDshModelPatchFile } from './dsh-protocol.mjs';

function extractDshTouchedFiles(toolName, input) {
  if (!/write|edit|patch/i.test(String(toolName || '')) || !input || typeof input !== 'object')
    return [];
  const candidate = input.path || input.file_path || input.filePath;
  return typeof candidate === 'string' && candidate ? [candidate] : [];
}

function resolveDshEventToolId(event) {
  return event.id || event.callId || event.toolCallId || 'dsh_tool';
}

function resolveDshEventToolName(event, fallback) {
  return event.name || event.tool || event.toolName || fallback;
}

function projectDshToolCall(event, ctx) {
  const id = resolveDshEventToolId(event);
  const name = resolveDshEventToolName(event, 'tool');
  const input = event.input ?? event.args ?? event.arguments;
  ctx.toolNames.set(id, name);
  ctx.tracker.upsertActivity({
    key: id,
    tool: name,
    status: 'running',
    input,
    touchedFiles: extractDshTouchedFiles(name, input),
  });
}

function projectDshToolResult(event, ctx) {
  const id = resolveDshEventToolId(event);
  const name = resolveDshEventToolName(event, ctx.toolNames.get(id) || 'tool');
  const isErr = Boolean(event.isError || event.is_error || event.error);
  ctx.tracker.upsertActivity({
    key: id,
    tool: name,
    status: isErr ? 'error' : 'done',
    output: event.error ?? event.output ?? event.result ?? event.content,
  });
}

const TERMINAL_DSH_TYPES = new Set(['final', 'result', 'done', 'turn/end']);
const TEXT_DSH_TYPES = new Set(['text', 'message', 'assistant_message', 'assistant/message']);
const TOOL_CALL_DSH_TYPES = new Set(['tool_call', 'tool/call']);
const TOOL_RESULT_DSH_TYPES = new Set(['tool_result', 'tool/result']);

function extractDshTextPayload(event) {
  for (const key of ['text', 'result', 'response', 'answer', 'output', 'content']) {
    if (typeof event?.[key] === 'string') return event[key];
  }
  return null;
}

function cleanDshStderr(stderr) {
  return String(stderr || '')
    .split(/\r?\n/)
    .map((l) => l.trimEnd())
    .filter((l) => l && !l.startsWith('dsh: reasoning:'))
    .join('\n');
}

function pickDshErrorText(candidates, fallback = 'DeepSeek Harness turn ended with error.') {
  for (const raw of candidates) {
    const text = typeof raw === 'string' ? raw.trim() : '';
    if (text) return text;
  }
  return fallback;
}

function extractDshTerminalError(event) {
  if (event?.reason?.kind === 'error') {
    return pickDshErrorText(
      [
        event.reason.error,
        event.reason.error?.message,
        event.reason.message,
        event.message,
        event.text,
      ],
      ''
    );
  }
  const explicitError = pickDshErrorText([event?.error, event?.error?.message], null);
  if (explicitError) return explicitError;
  if (event?.isError === true || event?.is_error === true) {
    return pickDshErrorText([event.message, event.text], '');
  }
  return null;
}

function applyDshTerminalEvent(event, { tracker, outcome, session }) {
  const terminalError = extractDshTerminalError(event);
  if (terminalError !== null) {
    outcome.markTerminalFailure(terminalError, undefined, { override: true });
    return;
  }
  const text = outcome.confirmCompletion({
    reply: extractDshTextPayload(event),
    usage: event.usage,
    conversationId: session.id,
  });
  if (text !== undefined)
    tracker.updateText({ key: `${session.id || 'dsh'}:final`, text, status: 'done' });
}

export const dshDriver = {
  id: 'dsh',
  displayName: 'DeepSeek Harness CLI',
  installHint:
    'DeepSeek Harness CLI (`dsh`) was not found. ' +
    'Install DeepSeek Harness and verify with `dsh --version`.',

  humanResumeCommand(conversationId, jobId) {
    return conversationId && jobId ? `cospan continue --id ${jobId} --wait --stdin` : null;
  },

  resolveConfig({ kind = 'send', model, effort, config } = {}) {
    return resolveDshModelAndEffort({ kind, model, effort, config });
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
    const permPreset =
      permissions !== 'restricted'
        ? 'danger-full-access'
        : effectiveReadonly
          ? 'read-only'
          : 'workspace-write';
    const patchFile = writeDshModelPatchFile({ workspace, model, effort });

    const args = [
      '--profile',
      'headless',
      ...(patchFile ? ['--patch', patchFile] : []),
      '--json',
      ...(kind !== 'ask' && conversationId ? ['--session-id', conversationId] : []),
      '--permission-mode',
      permPreset,
      '--approval-policy',
      'never',
      '-',
    ];
    return { args, stdinText: prompt, cwd: workspace };
  },

  parseForegroundOutput(options) {
    return replayForegroundNdjson({ ...options, driver: dshDriver, cleanStderr: cleanDshStderr });
  },

  createStreamSession({ onConversation } = {}) {
    const tracker = createActivityTracker();
    const toolNames = new Map();
    const session = createSessionCapturer(onConversation);
    const outcome = createStreamOutcome({
      target: 'dsh',
      displayName: 'DeepSeek Harness',
      tracker,
      defaultFailureMessage: 'DeepSeek Harness turn ended with error.',
    });
    const applyTextEvent = (event) => {
      const key = `${session.id || 'dsh'}:text`;
      if (typeof event.delta === 'string') {
        outcome.setCandidateReply(event.delta, { append: true });
        tracker.updateText({ key, text: event.delta, delta: true });
        return;
      }
      const full = extractDshTextPayload(event);
      if (full !== null) {
        outcome.setCandidateReply(full);
        tracker.updateText({ key, text: full, delta: false });
      }
    };

    return {
      warn: tracker.warn,
      snapshot: tracker.snapshot,
      writeStderr: outcome.noteStderr,
      acceptEvent(event) {
        tracker.touch();
        session.capture(event?.sessionId || event?.session_id || event?.session?.id);
        const type = event?.type;
        if (type === 'error') {
          outcome.markTerminalFailure(
            pickDshErrorText([event.message, event.error, event.error?.message], ''),
            'DeepSeek Harness stream error.'
          );
          return true;
        }
        if (TERMINAL_DSH_TYPES.has(type)) {
          applyDshTerminalEvent(event, { tracker, outcome, session });
          return true;
        }
        if (TEXT_DSH_TYPES.has(type)) {
          applyTextEvent(event);
          return false;
        }
        if (TOOL_CALL_DSH_TYPES.has(type)) projectDshToolCall(event, { tracker, toolNames });
        else if (TOOL_RESULT_DSH_TYPES.has(type))
          projectDshToolResult(event, { tracker, toolNames });
        return false;
      },
      finalize: outcome.finalize,
    };
  },
};
