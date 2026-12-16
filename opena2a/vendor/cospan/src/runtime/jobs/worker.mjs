import fs from 'node:fs';
import path from 'node:path';
import {
  computePorcelainDelta,
  FOOTER_DELTA_HEADER,
  FOOTER_WARNING_HEADER,
  gitBranch,
  gitPorcelain,
  wrapPrompt,
} from './envelope.mjs';
import { getDriver } from '../drivers/index.mjs';
import { runStreaming } from './stream-worker.mjs';
import { buildSpawnCommand, resolveTargetBinary } from '../targets/registry.mjs';
import {
  loadEffectiveConfig,
  resolveEffectivePermissions,
  resolveJobModelAndEffort,
} from '../targets/config.mjs';
import { die, durationToMs } from './contract.mjs';
import {
  finishJob,
  makeJobId,
  repoRoot,
  updateJob,
  updateState,
  workspaceStateDir,
} from './store.mjs';
import {
  buildJobArtifactPaths,
  resolveJobAttribution,
  runWorkerLifecycle,
  spawnDetachedWorkerProcess,
} from './worker-shared.mjs';

function buildInitialJobRecord(p) {
  return {
    id: p.id,
    target: p.driverId,
    ...p.baseMeta,
    status: 'running',
    pid: p.pid,
    worker_identity: null,
    started_at: new Date().toISOString(),
    conversation_id: p.conversationId,
    ...(p.continuedFrom ? { continued_from: p.continuedFrom } : {}),
    ...(p.restartedFrom ? { restarted_from: p.restartedFrom } : {}),
    ...p.paths,
  };
}

function resolveRequiredTargetBinary(driver) {
  const binary = resolveTargetBinary(driver.id);
  if (!binary) {
    const hint = driver.installHint || '';
    die(`target CLI "${driver.id}" is not installed or not found on PATH.\n${hint}`);
  }
  return binary;
}

export function launchDetachedJob(opts) {
  const {
    target,
    prompt,
    readonly,
    permissions = null,
    explicitConfigPath = null,
    raw,
    model,
    effort,
    timeout,
    prior = null,
    conversationId = null,
    continuedFrom = null,
    restartedFrom = null,
    callerHost = null,
    callerSessionId = null,
    env = null,
    flowMeta = null,
    cwd = process.cwd(),
  } = opts;
  const driver = getDriver(target);
  const binary = resolveRequiredTargetBinary(driver);
  const root = repoRoot(cwd);
  const { config } = loadEffectiveConfig({ workspaceRoot: root, explicitConfigPath });
  const effectivePermissions = permissions || resolveEffectivePermissions(config, driver.id);
  const resolvedCfg = resolveJobModelAndEffort({ driver, model, effort, config, prior });
  const id = makeJobId(driver.id);
  const paths = buildJobArtifactPaths(path.join(workspaceStateDir(root), 'jobs'), id);

  const baseMeta = {
    readonly: Boolean(readonly),
    permissions: effectivePermissions,
    raw: Boolean(raw),
    model: resolvedCfg.model,
    effort: resolvedCfg.effort,
    model_inherit: resolvedCfg.model === null,
    effort_inherit: driver.id !== 'agy' && resolvedCfg.effort === null,
    timeout,
    cwd,
    ...resolveJobAttribution(callerHost, callerSessionId, flowMeta),
  };
  const spec = {
    id,
    target: driver.id,
    binary,
    prompt,
    ...baseMeta,
    conversation_id: conversationId,
    continued_from: continuedFrom,
    restarted_from: restartedFrom,
    ...(env ? { env } : {}),
    root,
    created_at: new Date().toISOString(),
  };
  fs.writeFileSync(paths.spec_file, JSON.stringify(spec, null, 2) + '\n');

  const child = spawnDetachedWorkerProcess(id, cwd, paths.log_file);
  const record = buildInitialJobRecord({
    id,
    driverId: driver.id,
    baseMeta,
    pid: child.pid,
    conversationId,
    continuedFrom,
    restartedFrom,
    paths,
  });

  updateState((state) => {
    state.jobs.push(record);
  }, root);

  return record;
}

function appendWorkspaceDeltaReport(baseDeliverable, spec, delta, initialWarnings) {
  let deliverable = baseDeliverable;
  let hasWarnings = initialWarnings;
  if (spec.readonly && delta.length > 0) {
    hasWarnings = true;
    deliverable +=
      `\n\n---\n${FOOTER_WARNING_HEADER} Job ran with --readonly, ` +
      'but working-tree changes were detected during execution:\n' +
      delta.map((d) => `- ${d}`).join('\n');
  } else if (!spec.readonly && !spec.raw && delta.length > 0) {
    deliverable +=
      `\n\n---\n${FOOTER_DELTA_HEADER}\n` +
      delta
        .slice(0, 50)
        .map((d) => `- ${d}`)
        .join('\n') +
      (delta.length > 50 ? `\n- ... (${delta.length - 50} more)` : '');
  }
  return { deliverable, hasWarnings };
}

function finalizeCompletedWorkerJob({
  jobId,
  spec,
  driver,
  started,
  beforePorcelain,
  runResult,
  root,
}) {
  const delta = computePorcelainDelta(beforePorcelain, gitPorcelain(spec.cwd));
  const { deliverable, hasWarnings } = appendWorkspaceDeltaReport(
    (runResult.payload?.response || '').trimEnd(),
    spec,
    delta,
    Boolean(runResult.observationWarnings?.length)
  );
  const elapsed = ((Date.now() - started) / 1000).toFixed(1);
  const effortTag = spec.effort ? ` effort=${spec.effort}` : '';
  const permTag = spec.permissions || 'unrestricted';
  const sessionTag = runResult.payload?.conversation_id || 'none';
  process.stderr.write(
    `[cospan] target=${driver.id} model=${spec.model || 'default'}${effortTag} ` +
      `permissions=${permTag} duration=${elapsed}s session=${sessionTag}\n`
  );

  const job = finishJob(
    jobId,
    deliverable + '\n',
    {
      status: 'done',
      warnings: hasWarnings,
      native: runResult.native,
      ...(runResult.payload?.usage ? { usage: runResult.payload.usage } : {}),
    },
    root
  );
  if (job.status === 'done' && !job.warnings && job.progress_file) {
    try {
      fs.unlinkSync(job.progress_file);
    } catch {}
  }
}

function rememberWorkerSession(jobId, driverId, convId, root) {
  updateState((state) => {
    const j = state.jobs.find((x) => x.id === jobId);
    if (j) j.conversation_id = convId;
    state.sessions[jobId] = {
      target: driverId,
      conversation_id: convId,
      updated_at: new Date().toISOString(),
    };
  }, root);
}

function buildWorkerTargetEnv(spec) {
  const flowEnv = spec.flow_id
    ? { COSPAN_FLOW_ID: spec.flow_id, COSPAN_PARENT_JOB_ID: spec.id }
    : null;
  if (!flowEnv && !spec.env) return process.env;
  return { ...process.env, ...flowEnv, ...spec.env };
}

export async function cmdWorker(jobId) {
  const started = Date.now();
  await runWorkerLifecycle(jobId, {
    async run({ job, spec, root, signal }) {
      const driver = getDriver(spec.target);
      const beforePorcelain = gitPorcelain(spec.cwd);
      const wrappedPrompt = wrapPrompt({
        prompt: spec.prompt,
        cwd: spec.cwd,
        branch: gitBranch(spec.cwd),
        readonly: spec.readonly,
        preExistingPorcelain: beforePorcelain,
        isContinuation: Boolean(spec.conversation_id),
        raw: spec.raw,
      });
      const inv = driver.buildInvocation({
        kind: 'send',
        prompt: wrappedPrompt,
        model: spec.model,
        effort: spec.effort,
        timeout: spec.timeout,
        workspace: spec.root,
        readonly: spec.readonly,
        permissions: spec.permissions || 'unrestricted',
        conversationId: spec.conversation_id,
      });
      const spawnCmd = buildSpawnCommand(spec.binary, inv.args);
      const rememberSession = (convId) => rememberWorkerSession(jobId, driver.id, convId, root);

      const runResult = await runStreaming({
        driver,
        binary: spawnCmd.cmd,
        args: spawnCmd.args,
        windowsVerbatimArguments: Boolean(spawnCmd.windowsVerbatimArguments),
        stdinText: inv.stdinText,
        cwd: inv.cwd || spec.cwd,
        env: buildWorkerTargetEnv(spec),
        job,
        budget: durationToMs(spec.timeout),
        signal,
        update: (fields) => updateJob(jobId, fields, root),
        conversation: rememberSession,
      });
      if (runResult.payload?.conversation_id) rememberSession(runResult.payload.conversation_id);
      if (signal.aborted) {
        throw Object.assign(new Error('Execution canceled.'), {
          reason: 'canceled',
          native: runResult.native,
        });
      }
      finalizeCompletedWorkerJob({
        jobId,
        spec,
        driver,
        started,
        beforePorcelain,
        runResult,
        root,
      });
    },
  });
}
