import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const SELF_DIR = path.dirname(fileURLToPath(import.meta.url));
export const PACKAGE_ROOT = path.resolve(SELF_DIR, '..', '..', '..');
export const COSPAN_BIN_PATH = path.join(PACKAGE_ROOT, 'bin', 'cospan.mjs');

function readPackageVersion() {
  try {
    const pkg = JSON.parse(fs.readFileSync(path.join(PACKAGE_ROOT, 'package.json'), 'utf8'));
    return typeof pkg?.version === 'string' && pkg.version.trim() ? pkg.version.trim() : '0.2.3';
  } catch {
    return '0.2.3';
  }
}

export const PACKAGE_VERSION = readPackageVersion();

export function resolveCospanBinPath() {
  return process.env.COSPAN_BIN || COSPAN_BIN_PATH;
}

function shellQuote(p) {
  return `"${String(p).replaceAll('\\', '/').replaceAll('"', '\\"')}"`;
}

export function cliCommandPrefix(cospanBin = COSPAN_BIN_PATH) {
  return `node ${shellQuote(cospanBin)}`;
}
