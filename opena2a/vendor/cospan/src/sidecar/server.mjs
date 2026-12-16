#!/usr/bin/env node
// Compatibility launcher for existing Antigravity sidecar.json installs
// pointing at src/sidecar/server.mjs before re-running `cospan install`.
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { runSidecarCli, startSidecarServer } from '../hosts/sidebar/sidecar-server.mjs';

export { startSidecarServer };

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  await runSidecarCli(process.argv.slice(2));
}
