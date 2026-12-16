import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { buildSpawnCommand, resolveTargetBinary } from '../targets/registry.mjs';
import { loadEffectiveConfig, workspaceTrajectoryDir } from '../targets/config.mjs';

import { resolveDriverModelAndEffort, normalizeDriverEffort } from './shared.mjs';

import {
  NATIVE_DSH_EFFORTS,
  extractDshAgentDefaultModelFromText,
  inheritedDshPatch,
  modelFromDshConfig,
  readDshProfilePatch,
} from './dsh-profile.mjs';

export { extractDshAgentDefaultModelFromText } from './dsh-profile.mjs';

const MAX_RETAINED_PATCHES = 20;
const MODEL_ID = 'agent-default-model';

const DSH_EFFORT = {
  targetId: 'dsh',
  validEfforts: NATIVE_DSH_EFFORTS,
  expectedLabel: 'off|low|medium|high|xhigh|max',
  aliases: {
    none: { to: 'off' },
    minimal: { to: 'off' },
    medium: {
      to: 'high',
      warn:
        'cospan: dsh uses off|low|high|max reasoningEffort; ' + 'mapping --effort medium -> high\n',
    },
    xhigh: {
      to: 'max',
      warn:
        'cospan: dsh uses off|low|high|max reasoningEffort; ' + 'mapping --effort xhigh -> max\n',
    },
  },
};

export function normalizeDshEffort(effort, fallback) {
  return normalizeDriverEffort(effort, fallback, DSH_EFFORT);
}

function encodeDshModelWithProvider(mappedModel, provider) {
  if (!mappedModel || mappedModel.includes('/')) return mappedModel;
  return provider && provider !== 'deepseek-official' ? `${provider}/${mappedModel}` : mappedModel;
}

export function resolveDshModelAndEffort(options = {}) {
  return resolveDriverModelAndEffort({
    ...options,
    ...DSH_EFFORT,
    defaultSendModel: 'inherit',
    defaultSendEffort: 'inherit',
    defaultAskEffort: 'inherit',
    transformModel: (model, defaults) => encodeDshModelWithProvider(model, defaults.provider),
  });
}

function splitProviderAndModel(modelSpec, workspace) {
  if (modelSpec.includes('/')) {
    const slash = modelSpec.indexOf('/');
    return { provider: modelSpec.slice(0, slash), model: modelSpec.slice(slash + 1) };
  }
  const cfgProvider = loadEffectiveConfig({ workspaceRoot: workspace }).config?.defaults?.dsh
    ?.provider;
  return {
    provider: cfgProvider || 'deepseek-official',
    model: modelSpec,
  };
}

export function dshHomeDir() {
  return process.env.DSH_HOME || path.join(os.homedir(), '.dsh');
}

function inheritedDshProfile(dshHome, needsModel) {
  const desktop = readDshProfilePatch(dshHome, 'desktop');
  if (desktop === undefined) return readDshProfilePatch(dshHome, 'web');
  if (!needsModel || modelFromDshConfig(desktop?.get(MODEL_ID)?.config)) return desktop;
  const web = readDshProfilePatch(dshHome, 'web');
  return modelFromDshConfig(web?.get(MODEL_ID)?.config) ? web : desktop;
}

function probeDshProfileDefaultModel(workspace) {
  const binary = resolveTargetBinary('dsh');
  if (!binary) return null;
  const spawnCmd = buildSpawnCommand(binary, ['--profile', 'headless', '--dump-config']);
  const res = spawnSync(spawnCmd.cmd, spawnCmd.args, {
    cwd: workspace,
    encoding: 'utf8',
    timeout: 5000,
    windowsHide: true,
    windowsVerbatimArguments: Boolean(spawnCmd.windowsVerbatimArguments),
  });
  if (res.error || res.status !== 0) return null;
  return extractDshAgentDefaultModelFromText(res.stdout);
}

function resolveDshPatchTarget({ model, effort, workspace }, dshHome, config, hasRoutes) {
  if (model) return splitProviderAndModel(model, workspace);
  const configured = modelFromDshConfig(config);
  if (configured) return configured;
  const shouldProbe =
    hasRoutes || (effort && fs.existsSync(path.join(dshHome, 'profiles', 'headless')));
  const target = shouldProbe ? probeDshProfileDefaultModel(workspace) : null;
  if (target || !effort) return target;
  throw new Error(
    `cannot apply --effort "${effort}" for dsh when model is "inherit" because no configured ` +
      `provider/model was found in ${dshHome}; configure agent-default-model in ${dshHome} or ` +
      'pass an explicit --model (e.g. flash, pro, or <provider>/<model>)'
  );
}

function pruneOldPatchFiles(patchesDir) {
  try {
    const files = fs
      .readdirSync(patchesDir)
      .filter((f) => f.startsWith('dsh-patch-') && f.endsWith('.json'))
      .sort();
    for (const stale of files.slice(0, Math.max(0, files.length - MAX_RETAINED_PATCHES))) {
      fs.unlinkSync(path.join(patchesDir, stale));
    }
  } catch {}
}

export function writeDshModelPatchFile({ workspace, model, effort }) {
  const dshHome = dshHomeDir();
  const explicit = [readDshProfilePatch(dshHome), readDshProfilePatch(dshHome, 'headless')];
  const modelOwner = explicit.find((layer) => layer === null || layer?.has(MODEL_ID));
  const source = inheritedDshProfile(dshHome, !model && effort && modelOwner === undefined);
  const entries = [...(source?.values() || [])].filter(
    ({ id }) => !explicit.some((layer) => layer === null || layer?.has(id))
  );
  const modelLayer = modelOwner === undefined ? source : modelOwner;
  const config = modelLayer?.get(MODEL_ID)?.config;
  const hasRoutes = entries.some(({ id }) => id !== MODEL_ID);
  const target = resolveDshPatchTarget({ model, effort, workspace }, dshHome, config, hasRoutes);
  const patches = new Map();
  for (const entry of entries) {
    const patch = inheritedDshPatch(entry, target?.provider);
    if (patch) patches.set(entry.id, patch);
  }
  if (model || effort) {
    const reasoningEffort =
      effort || (NATIVE_DSH_EFFORTS.has(config?.reasoningEffort) && config.reasoningEffort);
    patches.set(MODEL_ID, {
      id: MODEL_ID,
      config: { ...target, ...(typeof reasoningEffort === 'string' ? { reasoningEffort } : {}) },
    });
  }
  if (!patches.size) return null;
  const patchesDir = path.join(workspaceTrajectoryDir(workspace), 'patches');
  fs.mkdirSync(patchesDir, { recursive: true });
  const rand = Math.random().toString(36).slice(2, 8);
  const filename = `dsh-patch-${Date.now()}-${process.pid}-${rand}.json`;
  const patchPath = path.join(patchesDir, filename);
  fs.writeFileSync(patchPath, JSON.stringify([...patches.values()], null, 2) + '\n', {
    flag: 'wx',
    mode: 0o600,
  });
  pruneOldPatchFiles(patchesDir);
  return patchPath;
}
