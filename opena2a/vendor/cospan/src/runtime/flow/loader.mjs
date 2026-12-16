import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { cospanHomeDir } from '../targets/config.mjs';
import { PACKAGE_ROOT } from '../targets/package-bin.mjs';

let importHookRegistered = false;

function packageModuleUrls() {
  return {
    flowUrl: pathToFileURL(path.join(PACKAGE_ROOT, 'src', 'runtime', 'flow', 'index.mjs')).href,
    cliUrl: pathToFileURL(path.join(PACKAGE_ROOT, 'src', 'cli.mjs')).href,
  };
}

export async function ensureFlowImportHook({
  loadModule = () => import('node:module'),
  force = false,
} = {}) {
  if (importHookRegistered && !force) return true;
  const nodeModule = await loadModule();
  if (typeof nodeModule?.register !== 'function') {
    throw new Error('cospan/flow requires Node.js >= 20.6 (node:module register support).');
  }
  const { flowUrl, cliUrl } = packageModuleUrls();
  const hookCode = [
    "import fs from 'node:fs';",
    "import { fileURLToPath } from 'node:url';",
    'const TEXT_IMPORT_RE = /\\.(?:md|txt)$/iu;',
    'export async function resolve(specifier, context, nextResolve) {',
    `  if (specifier === 'cospan/flow') {`,
    `    return { shortCircuit: true, url: ${JSON.stringify(flowUrl)} };`,
    '  }',
    `  if (specifier === 'cospan') return { shortCircuit: true, url: ${JSON.stringify(cliUrl)} };`,
    '  return nextResolve(specifier, context);',
    '}',
    'export async function load(url, context, nextLoad) {',
    "  if (url.startsWith('file:')) {",
    '    const parsed = new URL(url);',
    '    if (TEXT_IMPORT_RE.test(parsed.pathname)) {',
    '      parsed.search = "";',
    '      parsed.hash = "";',
    "      const text = fs.readFileSync(fileURLToPath(parsed), 'utf8');",
    '      return {',
    "        format: 'module',",
    '        shortCircuit: true,',
    '        source: `export default ${JSON.stringify(text)};\\n`,',
    '      };',
    '    }',
    '  }',
    '  return nextLoad(url, context);',
    '}',
  ].join('\n');
  nodeModule.register(`data:text/javascript;charset=utf-8,${encodeURIComponent(hookCode)}`);
  importHookRegistered = true;
  return true;
}

function isRegularFile(filePath) {
  try {
    return fs.statSync(filePath).isFile();
  } catch {
    return false;
  }
}

function isDirectory(dirPath) {
  try {
    return fs.statSync(dirPath).isDirectory();
  } catch {
    return false;
  }
}

function looksLikeExplicitPath(specifier) {
  return (
    specifier.endsWith('.mjs') ||
    specifier.includes('/') ||
    specifier.includes('\\') ||
    specifier.startsWith('.')
  );
}

function resolveExplicitFlowPath(raw, workspaceRoot) {
  const resolved = path.resolve(workspaceRoot, raw);
  if (isRegularFile(resolved)) {
    const base = path.basename(resolved);
    const name =
      base === 'flow.mjs'
        ? path.basename(path.dirname(resolved)) || 'flow'
        : path.basename(resolved, '.mjs');
    return { name, filePath: resolved, scope: 'explicit' };
  }
  if (isDirectory(resolved)) {
    const entry = path.join(resolved, 'flow.mjs');
    if (isRegularFile(entry)) {
      return { name: path.basename(resolved), filePath: entry, scope: 'explicit' };
    }
    throw new Error(`Flow directory "${resolved}" is missing flow.mjs.`);
  }
  throw new Error(`Flow script not found: ${resolved}`);
}

function resolveNamedFlowInDir(flowsDir, cleanName) {
  const packagedPath = path.join(flowsDir, cleanName, 'flow.mjs');
  if (isRegularFile(packagedPath)) return packagedPath;
  const flatPath = path.join(flowsDir, `${cleanName}.mjs`);
  if (isRegularFile(flatPath)) return flatPath;
  return null;
}

export function resolveFlowFile(specifier, workspaceRoot = process.cwd()) {
  const raw = String(specifier || '').trim();
  if (!raw) throw new Error('Flow name or `.mjs` file/directory path is required.');

  if (looksLikeExplicitPath(raw)) {
    return resolveExplicitFlowPath(raw, workspaceRoot);
  }

  const cleanName = raw.replace(/\.mjs$/iu, '');
  const wsDir = path.join(workspaceRoot, '.cospan', 'flows');
  const wsHit = resolveNamedFlowInDir(wsDir, cleanName);
  if (wsHit) return { name: cleanName, filePath: wsHit, scope: 'workspace' };

  const globalDir = path.join(cospanHomeDir(), 'flows');
  const globalHit = resolveNamedFlowInDir(globalDir, cleanName);
  if (globalHit) return { name: cleanName, filePath: globalHit, scope: 'global' };

  throw new Error(
    `Flow "${cleanName}" not found. Checked:\n` +
      `  - ${path.join(wsDir, cleanName, 'flow.mjs')}\n` +
      `  - ${path.join(wsDir, `${cleanName}.mjs`)}\n` +
      `  - ${path.join(globalDir, cleanName, 'flow.mjs')}\n` +
      `  - ${path.join(globalDir, `${cleanName}.mjs`)}`
  );
}

function safeReadDirEntries(dirPath) {
  try {
    return fs.readdirSync(dirPath, { withFileTypes: true });
  } catch {
    return [];
  }
}

function collectScopedFlows(dirPath) {
  const byName = new Map();
  if (!isDirectory(dirPath)) return byName;
  const entries = safeReadDirEntries(dirPath);

  for (const entry of entries) {
    const packaged = path.join(dirPath, entry.name, 'flow.mjs');
    if (isRegularFile(packaged)) byName.set(entry.name, packaged);
  }
  for (const entry of entries) {
    if (!entry.name.endsWith('.mjs')) continue;
    const flatPath = path.join(dirPath, entry.name);
    const name = entry.name.slice(0, -4);
    if (!byName.has(name) && isRegularFile(flatPath)) byName.set(name, flatPath);
  }
  return byName;
}

function scanFlowDir(dirPath, scope, seenNames) {
  const byName = collectScopedFlows(dirPath);
  const sortedNames = [...byName.keys()].sort((a, b) => a.localeCompare(b));
  return sortedNames.map((name) => {
    const shadowed = seenNames.has(name);
    seenNames.add(name);
    return { name, scope, path: byName.get(name), shadowed };
  });
}

export function listFlows(workspaceRoot = process.cwd()) {
  const seen = new Set();
  const wsFlows = scanFlowDir(path.join(workspaceRoot, '.cospan', 'flows'), 'workspace', seen);
  const globalFlows = scanFlowDir(path.join(cospanHomeDir(), 'flows'), 'global', seen);
  return [...wsFlows, ...globalFlows];
}

export async function loadFlowRunner(flowFile, opts = {}) {
  await ensureFlowImportHook(opts);
  const mod = await import(pathToFileURL(flowFile).href);
  const fn = mod?.default;
  if (typeof fn !== 'function') {
    throw new Error(`Flow module "${flowFile}" must export a default async function.`);
  }
  return fn;
}
