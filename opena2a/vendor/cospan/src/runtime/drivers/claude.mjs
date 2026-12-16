import { createActivityTracker, excerpt } from '../observation.mjs';
import { createSessionCapturer, resolveDriverModelAndEffort, parseJsonStdout } from './shared.mjs';
import { createStreamOutcome, assertForegroundExitOk } from './stream-outcome.mjs';

const FILE_MUTATION_TOOLS = new Set(['edit', 'write', 'multiedit', 'notebookedit']);

export function resolveClaudeModelAndEffort(options = {}) {
  return resolveDriverModelAndEffort({
    ...options,
    targetId: 'claude',
    defaultSendModel: 'sonnet',
    defaultSendEffort: 'high',
    defaultAskEffort: 'low',
  });
}

function buildClaudePermissionFlags({ readonly, permissions }) {
  if (permissions !== 'restricted') {
    return readonly
      ? ['--dangerously-skip-permissions', '--disallowed-tools', 'Edit,Write,NotebookEdit']
      : ['--dangerously-skip-permissions'];
  }
  return readonly
    ? ['--restricted', '--permission-mode', 'plan', '--permission-prompts', 'none']
    : ['--permission-mode', 'acceptEdits', '--permission-prompts', 'none'];
}

function extractTouchedFilesFromToolUse(toolName, input) {
  if (
    !FILE_MUTATION_TOOLS.has(String(toolName || '').toLowerCase()) ||
    !input ||
    typeof input !== 'object'
  ) {
    return [];
  }
  const candidate = input.file_path || input.notebook_path || input.path;
  return typeof candidate === 'string' && candidate ? [candidate] : [];
}

function joinClaudeErrorsArray(errors) {
  if (!Array.isArray(errors) || !errors.length) return '';
  return errors
    .map((e) => (typeof e === 'string' ? e : e?.message || JSON.stringify(e)))
    .filter(Boolean)
    .join('; ');
}

function extractClaudeErrorMessage(obj, fallback = 'Claude Code execution failed.') {
  if (!obj || typeof obj !== 'object') return fallback;
  const candidates = [
    typeof obj.result === 'string' ? obj.result.trim() : '',
    joinClaudeErrorsArray(obj.errors),
    typeof obj.error === 'string' ? obj.error : '',
    typeof obj.error?.message === 'string' ? obj.error.message : '',
    typeof obj.message === 'string' ? obj.message : '',
  ];
  return candidates.find(Boolean) || fallback;
}

function isClaudeErrorResult(obj) {
  if (!obj || typeof obj !== 'object') return false;
  if (obj.is_error === true || Boolean(obj.error)) return true;
  return typeof obj.subtype === 'string' && obj.subtype.startsWith('error');
}

function projectAssistantBlocks(blocks, ctx) {
  if (!Array.isArray(blocks)) return;
  for (const block of blocks) {
    if (!block || typeof block !== 'object') continue;
    if (block.type === 'text' && typeof block.text === 'string') {
      ctx.outcome.setCandidateReply(block.text);
      ctx.tracker.updateText({
        key: `${ctx.session.id || 'claude'}:text`,
        text: block.text,
        delta: false,
      });
    } else if (block.type === 'tool_use') {
      const id = block.id || `tool_${Date.now()}`;
      const name = block.name || 'tool';
      ctx.toolNames.set(id, name);
      ctx.tracker.upsertActivity({
        key: id,
        tool: name,
        status: 'running',
        input: block.input,
        touchedFiles: extractTouchedFilesFromToolUse(name, block.input),
      });
    }
  }
}

function projectUserToolResults(blocks, ctx) {
  if (!Array.isArray(blocks)) return;
  for (const block of blocks) {
    if (block?.type !== 'tool_result') continue;
    const id = block.tool_use_id || 'tool_result';
    const tool = ctx.toolNames.get(id) || 'tool';
    ctx.tracker.upsertActivity({
      key: id,
      tool,
      status: block.is_error ? 'error' : 'done',
      output: block.content,
    });
  }
}

function claudeResultMetadata(resultEvent) {
  return {
    ...(typeof resultEvent?.subtype === 'string'
      ? { subtype: excerpt(resultEvent.subtype, 128).text }
      : {}),
    ...(typeof resultEvent?.total_cost_usd === 'number'
      ? { total_cost_usd: resultEvent.total_cost_usd }
      : {}),
  };
}

export const claudeDriver = {
  id: 'claude',
  displayName: 'Anthropic Claude Code CLI',
  installHint:
    'Claude Code CLI was not found. Install `@anthropic-ai/claude-code` or `brew install claude`' +
    ' and verify with `claude --version`.',

  humanResumeCommand(conversationId) {
    return conversationId ? `claude --resume ${conversationId}` : null;
  },

  resolveConfig({ kind = 'send', model, effort, config } = {}) {
    return resolveClaudeModelAndEffort({ kind, model, effort, config });
  },

  buildInvocation({
    kind = 'send',
    prompt,
    model,
    effort = 'high',
    workspace,
    readonly = false,
    permissions = 'unrestricted',
    conversationId = null,
  }) {
    const effectiveReadonly = kind === 'ask' || Boolean(readonly);
    const formatFlags =
      kind === 'ask'
        ? ['--output-format', 'json', '--no-session-persistence']
        : ['--output-format', 'stream-json', '--verbose'];
    const resumeFlags = kind !== 'ask' && conversationId ? ['--resume', conversationId] : [];
    const permFlags = buildClaudePermissionFlags({ readonly: effectiveReadonly, permissions });
    const modelFlags = [
      ...(model ? ['--model', model] : []),
      ...(effort ? ['--effort', effort] : []),
    ];

    const args = [
      '-p',
      ...formatFlags,
      '--add-dir',
      workspace,
      ...resumeFlags,
      ...permFlags,
      ...modelFlags,
    ];
    return { args, stdinText: prompt, cwd: workspace };
  },

  parseForegroundOutput({ stdout, stderr, exitCode, signal = null }) {
    const parsed = parseJsonStdout(stdout, {
      selectArray: (items) => items.findLast((item) => item?.type === 'result') || items.at(-1),
    });
    const native = {
      target: 'claude',
      exit_code: exitCode,
      ...(signal ? { signal } : {}),
      ...claudeResultMetadata(parsed),
    };
    if (isClaudeErrorResult(parsed)) {
      const msg = extractClaudeErrorMessage(parsed);
      throw Object.assign(new Error(msg), {
        native: { ...native, stream_error: excerpt(msg, 512).text },
      });
    }
    assertForegroundExitOk({ displayName: 'Claude Code', exitCode, signal, stderr, native });
    if (!parsed || typeof parsed !== 'object') {
      const detail = (stderr || stdout || '').trim();
      throw Object.assign(
        new Error(`claude ask did not return parseable JSON (exit ${exitCode}): ${detail}`),
        { native }
      );
    }
    return {
      response: typeof parsed.result === 'string' ? parsed.result : '',
      conversationId: parsed.session_id || null,
      usage: parsed.usage || null,
      native,
    };
  },

  createStreamSession({ onConversation = () => {} } = {}) {
    const tracker = createActivityTracker();
    const toolNames = new Map();
    const session = createSessionCapturer(onConversation);
    const outcome = createStreamOutcome({ target: 'claude', displayName: 'Claude Code', tracker });
    let resultEvent = null;
    const projCtx = { tracker, toolNames, session, outcome };

    return {
      warn: tracker.warn,
      snapshot: tracker.snapshot,
      writeStderr: outcome.noteStderr,
      acceptEvent(event) {
        tracker.touch();
        session.capture(event?.session_id);
        const type = event?.type;
        if (type === 'assistant') {
          projectAssistantBlocks(event.message?.content, projCtx);
          return false;
        }
        if (type === 'user') {
          projectUserToolResults(event.message?.content, projCtx);
          return false;
        }
        if (type === 'result') {
          resultEvent = event;
          if (isClaudeErrorResult(event)) {
            outcome.markTerminalFailure(extractClaudeErrorMessage(event));
            return true;
          }
          outcome.confirmCompletion({
            reply: event.result,
            usage: event.usage,
            conversationId: session.id,
          });
          if (typeof event.result === 'string') {
            tracker.updateText({
              key: `${session.id || 'claude'}:final`,
              text: event.result,
              status: 'done',
            });
          }
          return true;
        }
        if (type === 'error') {
          outcome.markTerminalFailure(extractClaudeErrorMessage(event, ''), 'Claude stream error.');
        }
        return false;
      },
      finalize(exitOrCtx) {
        return outcome.finalize(exitOrCtx, claudeResultMetadata(resultEvent));
      },
    };
  },
};
