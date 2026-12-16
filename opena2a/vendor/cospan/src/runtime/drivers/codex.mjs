import { createActivityTracker, excerpt } from '../observation.mjs';
import {
  createSessionCapturer,
  resolveDriverModelAndEffort,
  replayForegroundNdjson,
} from './shared.mjs';
import { createStreamOutcome } from './stream-outcome.mjs';

function cleanCodexStderr(stderr) {
  return String(stderr || '')
    .split(/\r?\n/)
    .map((l) => l.trimEnd())
    .filter((l) => l && !l.startsWith('WARNING: proceeding, even though we could not update PATH:'))
    .join('\n');
}

export function resolveCodexModelAndEffort(options = {}) {
  return resolveDriverModelAndEffort({
    ...options,
    targetId: 'codex',
    defaultSendModel: 'gpt-6.2-sol',
    defaultSendEffort: 'high',
    defaultAskEffort: 'low',
  });
}

function mapItemStatus(rawStatus, eventType) {
  if (rawStatus === 'failed' || rawStatus === 'declined' || rawStatus === 'errored') return 'error';
  if (rawStatus === 'completed' || eventType === 'item.completed') return 'done';
  return 'running';
}

function projectFileChangeItem(item, key, status, tracker) {
  const changes = Array.isArray(item.changes) ? item.changes : null;
  const paths = changes ? changes.map((c) => c.path).filter(Boolean) : [];
  const summary = changes
    ? changes.map((c) => `${c.kind || 'edit'} ${c.path}`).join(', ')
    : 'patch';
  tracker.upsertActivity({ key, tool: 'file_change', status, input: summary, touchedFiles: paths });
}

const ITEM_PROJECTORS = {
  agent_message(item, key, status, ctx) {
    if (typeof item.text === 'string') {
      ctx.outcome.setCandidateReply(item.text);
      ctx.tracker.updateText({ key, text: item.text, delta: false, status });
    }
  },
  command_execution(item, key, status, ctx) {
    const fallbackOut = item.exit_code != null ? `exit ${item.exit_code}` : undefined;
    ctx.tracker.upsertActivity({
      key,
      tool: 'command_execution',
      status,
      input: item.command,
      output: item.aggregated_output || fallbackOut,
    });
  },
  file_change(item, key, status, ctx) {
    projectFileChangeItem(item, key, status, ctx.tracker);
  },
  mcp_tool_call(item, key, status, ctx) {
    const toolLabel =
      item.server && item.tool ? `mcp:${item.server}/${item.tool}` : 'mcp_tool_call';
    ctx.tracker.upsertActivity({
      key,
      tool: toolLabel,
      status,
      input: item.arguments,
      output: item.error || item.result,
    });
  },
  web_search(item, key, status, ctx) {
    ctx.tracker.upsertActivity({ key, tool: 'web_search', status, input: item.query });
  },
  collab_tool_call(item, key, status, ctx) {
    ctx.tracker.upsertActivity({
      key,
      tool: `collab:${item.tool || 'call'}`,
      status,
      input: item.prompt,
    });
  },
  error(item, _key, _status, ctx) {
    if (!item.message) return;
    const bounded = excerpt(item.message, 256).text;
    if (ctx.itemErrors.length < 3) ctx.itemErrors.push({ message: bounded });
    ctx.tracker.warn(bounded);
  },
};

function buildRestrictedExecPermFlags(readonly, isResume) {
  if (isResume) {
    const mode = readonly ? 'sandbox_mode="read-only"' : 'sandbox_mode="workspace-write"';
    return ['-c', mode, '-c', 'approval_policy="never"'];
  }
  return ['-s', readonly ? 'read-only' : 'workspace-write', '-c', 'approval_policy="never"'];
}

export const codexDriver = {
  id: 'codex',
  displayName: 'OpenAI Codex CLI',
  installHint:
    'Codex CLI was not found. Install `@openai/codex` or Codex.app ' +
    'and verify with `codex --version`.',

  humanResumeCommand(conversationId) {
    return conversationId ? `codex resume ${conversationId}` : null;
  },

  resolveConfig({ kind = 'send', model, effort, config } = {}) {
    return resolveCodexModelAndEffort({ kind, model, effort, config });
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
    const unrestricted = permissions !== 'restricted';
    const modelFlags = [
      ...(model ? ['-m', model] : []),
      ...(effort ? ['-c', `model_reasoning_effort="${effort}"`] : []),
    ];

    if (kind === 'ask') {
      const permFlags = unrestricted
        ? ['--dangerously-bypass-approvals-and-sandbox']
        : ['-s', 'read-only', '-c', 'approval_policy="never"'];
      const args = [
        'exec',
        '--json',
        '--ephemeral',
        '-C',
        workspace,
        '--skip-git-repo-check',
        ...permFlags,
        ...modelFlags,
        '-',
      ];
      return { args, stdinText: prompt, cwd: workspace };
    }

    if (conversationId) {
      // IMPORTANT: `codex exec resume` does NOT accept `-C` or `-s` flags!
      const permFlags = unrestricted
        ? ['--dangerously-bypass-approvals-and-sandbox']
        : buildRestrictedExecPermFlags(readonly, true);
      const args = [
        'exec',
        'resume',
        '--json',
        '--skip-git-repo-check',
        ...permFlags,
        ...modelFlags,
        conversationId,
        '-',
      ];
      return { args, stdinText: prompt, cwd: workspace };
    }

    const permFlags = unrestricted
      ? ['--dangerously-bypass-approvals-and-sandbox']
      : buildRestrictedExecPermFlags(readonly, false);
    const args = [
      'exec',
      '--json',
      '-C',
      workspace,
      '--skip-git-repo-check',
      ...permFlags,
      ...modelFlags,
      '-',
    ];
    return { args, stdinText: prompt, cwd: workspace };
  },

  parseForegroundOutput(options) {
    return replayForegroundNdjson({
      ...options,
      driver: codexDriver,
      cleanStderr: cleanCodexStderr,
    });
  },

  createStreamSession({ onConversation } = {}) {
    const tracker = createActivityTracker();
    const session = createSessionCapturer(onConversation);
    const outcome = createStreamOutcome({
      target: 'codex',
      displayName: 'Codex',
      tracker,
      defaultFailureMessage: 'Codex turn failed.',
    });
    const itemErrors = [];
    const projCtx = { tracker, itemErrors, outcome };

    const dispatchItemEvent = (type, item) => {
      if (type !== 'item.started' && type !== 'item.updated' && type !== 'item.completed') return;
      const projector = item && typeof item === 'object' ? ITEM_PROJECTORS[item.type] : null;
      if (projector) {
        projector(
          item,
          `${session.id || 'thread'}:${item.id || 'item'}`,
          mapItemStatus(item.status, type),
          projCtx
        );
      }
    };

    return {
      warn: tracker.warn,
      snapshot: tracker.snapshot,
      writeStderr: outcome.noteStderr,
      acceptEvent(event) {
        tracker.touch();
        const type = event?.type;
        if (type === 'thread.started') {
          session.capture(event.thread_id);
          return false;
        }
        if (type === 'turn.started') {
          outcome.resetCompletion();
          return false;
        }
        if (type === 'turn.completed') {
          outcome.confirmCompletion({ usage: event.usage || null, conversationId: session.id });
          return true;
        }
        if (type === 'turn.failed') {
          outcome.markTerminalFailure(event.error?.message);
          return true;
        }
        if (type === 'error') {
          outcome.recordDiagnostic(event.message);
          return false;
        }
        dispatchItemEvent(type, event?.item);
        return false;
      },
      finalize(exitOrCtx) {
        return outcome.finalize(exitOrCtx, itemErrors.length ? { errors: [...itemErrors] } : {});
      },
    };
  },
};
