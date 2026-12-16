import { createSessionCapturer, parseJsonStdout } from './shared.mjs';
import { assertForegroundExitOk, createStreamOutcome } from './stream-outcome.mjs';
import { createActivityTracker } from '../observation.mjs';
import {
  createAgyErrorCollector,
  formatAgyNativeResult,
  resolveAgyModel,
} from './agy-protocol.mjs';

export { createAgyErrorCollector, isAgyEffortFamily, resolveAgyModel } from './agy-protocol.mjs';

function mapStepState(rawState) {
  if (rawState === 'ACTIVE') return 'running';
  if (rawState === 'DONE') return 'done';
  return 'unknown';
}

function projectAgyToolStep(step, key, state, tracker) {
  const info = step.tool_info || {};
  const isError = Boolean(info.error || step.error || /ERROR|FAIL/.test(step.state || ''));
  const toolName = step.tool_name || info.name || 'unknown';
  const touched =
    /write_file|edit_file/i.test(toolName) && typeof info.parameters?.Path === 'string'
      ? [info.parameters.Path]
      : [];
  tracker.upsertActivity({
    key,
    stepIndex: step.step_index,
    tool: toolName,
    status: isError ? 'error' : state,
    input: info.parameters,
    output: info.error || step.error || info.output,
    touchedFiles: touched,
  });
}

function projectAgyStepUpdate(step, conversationId, tracker) {
  if (!step || !Number.isInteger(step.step_index)) {
    tracker.warn('Unrecognized step retained in raw output.');
    return;
  }
  const key = `${conversationId || 'conv'}:${step.step_index}`;
  const state = mapStepState(step.state);
  if (step.step_type === 'tool') {
    projectAgyToolStep(step, key, state, tracker);
  } else if (step.step_type === 'agent_response') {
    tracker.updateText({
      key,
      stepIndex: step.step_index,
      text: step.text_delta || '',
      delta: true,
      status: state,
    });
  }
}

export const agyDriver = {
  id: 'agy',
  displayName: 'Google Antigravity CLI',
  installHint:
    'AGY CLI was not found. Install it from https://antigravity.google/docs/cli/install and verify with `agy --version`.',
  // Serialize macOS launches until `init` so concurrent expired-token refreshes
  // do not collide in Keychain and evict Antigravity Desktop's shared session.
  startupGate: {
    isReady: (event) => event?.event === 'init',
  },

  humanResumeCommand(conversationId) {
    return conversationId ? `agy --conversation ${conversationId}` : null;
  },

  resolveConfig({ kind = 'send', model, effort, config } = {}) {
    return {
      model: resolveAgyModel({ kind, model, effort, config }),
      effort: effort || null,
    };
  },

  buildInvocation({
    kind = 'send',
    prompt,
    model,
    timeout,
    workspace,
    readonly = false,
    permissions = 'unrestricted',
    conversationId = null,
  }) {
    const format = kind === 'ask' ? 'json' : 'stream-json';
    const args = [
      '--model',
      model,
      '--output-format',
      format,
      '--print-timeout',
      timeout,
      '--add-dir',
      workspace,
    ];
    if (conversationId) args.push('--conversation', conversationId);
    if (kind === 'ask' || readonly) args.push('--mode', 'plan');
    args.push(permissions !== 'restricted' ? '--dangerously-skip-permissions' : '--sandbox');
    return { args, stdinText: prompt, cwd: workspace };
  },

  parseForegroundOutput({ stdout, stderr, exitCode, signal = null }) {
    const collector = createAgyErrorCollector();
    collector.write(stderr || '');
    collector.end();
    const parsed = parseJsonStdout(stdout, { unwrapLine: (obj) => obj.result || obj });
    const native = formatAgyNativeResult(parsed, collector.snapshot(), exitCode);
    if (signal) native.signal = signal;
    if (parsed?.status === 'ERROR' || parsed?.error) {
      throw Object.assign(new Error(parsed.error || `agy returned status ${parsed.status}`), {
        native,
      });
    }
    assertForegroundExitOk({ displayName: 'agy', exitCode, signal, stderr, native });
    if (!parsed || typeof parsed !== 'object') {
      throw Object.assign(
        new Error(`agy ask did not return parseable JSON (exit ${exitCode}): ${stderr || stdout}`),
        {
          native,
        }
      );
    }
    return {
      response: typeof parsed.response === 'string' ? parsed.response : '',
      conversationId: parsed.conversation_id || null,
      usage: parsed.stats || parsed.usage || null,
      native,
    };
  },

  createStreamSession({ onConversation = () => {} } = {}) {
    const tracker = createActivityTracker();
    const errorCollector = createAgyErrorCollector();
    const session = createSessionCapturer(onConversation);
    const outcome = createStreamOutcome({ target: 'agy', displayName: 'agy', tracker });
    let resultPayload = null;

    return {
      warn: tracker.warn,
      snapshot: tracker.snapshot,
      writeStderr(chunk) {
        errorCollector.write(chunk);
        outcome.noteStderr(chunk);
      },
      acceptEvent(event) {
        tracker.touch();
        const body = event?.[event.event] || event;
        session.capture(body?.conversation_id);
        if (event.event === 'init') return false;
        if (event.event === 'result' && event.result && typeof event.result === 'object') {
          resultPayload = event.result;
          if (resultPayload.status === 'ERROR' || resultPayload.error) {
            outcome.markTerminalFailure(
              resultPayload.error,
              `agy returned status ${resultPayload.status}`
            );
          } else {
            outcome.confirmCompletion({
              reply: resultPayload.response,
              usage: resultPayload.stats || resultPayload.usage,
              conversationId: session.id,
            });
          }
          return true;
        }
        if (event.event !== 'step_update') {
          tracker.warn('Unknown event retained in raw output.');
          return false;
        }
        const step = event.step_update;
        if (step?.step_type === 'agent_response') {
          outcome.setCandidateReply(step.text_delta, { append: true });
        }
        projectAgyStepUpdate(step, session.id, tracker);
        return false;
      },
      finalize(exitOrCtx) {
        errorCollector.end();
        const exitCode = typeof exitOrCtx === 'number' ? exitOrCtx : exitOrCtx?.exitCode;
        const metadata = formatAgyNativeResult(resultPayload, errorCollector.snapshot(), exitCode);
        return outcome.finalize(exitOrCtx, metadata);
      },
    };
  },
};
