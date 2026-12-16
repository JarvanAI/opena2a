#!/usr/bin/env node
import fs from 'node:fs';
import { PACKAGE_ROOT } from '../../runtime/targets/package-bin.mjs';
import { createServer } from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { listGlobalRepos, resolveSidebarJobRoot, resolveSidebarRepo } from './global-index.mjs';
import {
  cancelBoardJob,
  deleteBoardJob,
  listWorkspaceBoard,
  readBoardJobDetail,
} from './state.mjs';

const WEB_DIR = path.join(PACKAGE_ROOT, 'web');
const BIND_HOST = '127.0.0.1';
const MAX_JSON_BODY_BYTES = 64 * 1024;

function buildStaticFiles(webDir) {
  return {
    '/board.css': {
      file: path.join(webDir, 'cospan-board.css'),
      type: 'text/css; charset=utf-8',
    },
    '/flow-view.js': {
      file: path.join(webDir, 'cospan-flow-view.js'),
      type: 'application/javascript; charset=utf-8',
    },
    '/board.js': {
      file: path.join(webDir, 'cospan-board.js'),
      type: 'application/javascript; charset=utf-8',
    },
    '/sidecar-bridge.js': {
      file: path.join(webDir, 'sidecar-bridge.js'),
      type: 'application/javascript; charset=utf-8',
    },
  };
}

function loadStaticAssets(staticFiles) {
  const assets = new Map();
  for (const [route, meta] of Object.entries(staticFiles)) {
    assets.set(route, { type: meta.type, content: fs.readFileSync(meta.file, 'utf8') });
  }
  return assets;
}

const INDEX_HTML =
  '<!DOCTYPE html>\n' +
  '<html lang="en">\n' +
  '<head>\n' +
  '  <meta charset="utf-8" />\n' +
  '  <meta name="viewport" content="width=device-width, initial-scale=1" />\n' +
  '  <title>Cospan</title>\n' +
  '  <link rel="stylesheet" href="/board.css" />\n' +
  '</head>\n' +
  '<body>\n' +
  '  <div id="cospan-root" style="height:100vh;width:100vw;overflow:hidden"></div>\n' +
  '  <script src="/flow-view.js"></script>\n' +
  '  <script src="/board.js"></script>\n' +
  '  <script src="/sidecar-bridge.js"></script>\n' +
  '</body>\n' +
  '</html>\n';

function sendResponse(res, status, contentType, body) {
  res.writeHead(status, {
    'Content-Type': contentType,
    'Cache-Control': 'no-store',
  });
  res.end(body);
}

function sendJson(res, status, payload) {
  sendResponse(res, status, 'application/json; charset=utf-8', JSON.stringify(payload));
}

function isAuthorizedRequest(req, url, expectedToken) {
  if (req.method === 'GET' && !url.pathname.startsWith('/api/')) return true;
  return Boolean(expectedToken && req.headers['x-sidecar-token'] === expectedToken);
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    let total = 0;
    const chunks = [];
    req.on('data', (chunk) => {
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      total += buf.length;
      if (total > MAX_JSON_BODY_BYTES) {
        reject(new Error('Request body too large'));
        req.destroy();
        return;
      }
      chunks.push(buf);
    });
    req.on('end', () => {
      const text = Buffer.concat(chunks).toString('utf8').trim();
      if (!text) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(text));
      } catch {
        reject(new Error('Invalid JSON body'));
      }
    });
    req.on('error', reject);
  });
}

function workspaceRoots(url, fallback, bodyWorkspace) {
  const requested = bodyWorkspace ?? url.searchParams.getAll('workspace');
  const roots = (Array.isArray(requested) ? requested : [requested]).filter(
    (root) => typeof root === 'string' && root.trim()
  );
  const inputs = roots.length ? roots : [fallback || process.cwd()].flat();
  return inputs.map((root) => {
    const value = root.trim();
    return value.startsWith('file://') ? value : path.resolve(value);
  });
}

function serveBoard(res, url, roots) {
  const q = url.searchParams;
  const callerSessionId =
    (q.get('conversationId') ?? process.env.ANTIGRAVITY_CONVERSATION_ID) || null;
  if (url.pathname === '/api/repos') {
    sendJson(res, 200, { ok: true, ...listGlobalRepos(roots, { callerSessionId }) });
    return;
  }
  const repo = q.has('repo') ? resolveSidebarRepo(roots, q.get('repo')) : undefined;
  if (repo === null) {
    sendJson(res, 404, { ok: false, error: 'Unknown repository.' });
    return;
  }
  const scope = q.get('scope');
  const board = listWorkspaceBoard(roots, {
    callerSessionId,
    scope,
    repo,
    kind: q.get('kind') || undefined,
    limit: q.has('limit') ? Number(q.get('limit')) : undefined,
    offset: q.has('offset') ? Number(q.get('offset')) : undefined,
    focusId: q.get('focusId') || undefined,
  });
  sendJson(res, 200, { ok: true, ...board });
}

function serveGetRoute(res, url, workspaceFallback, staticFiles, staticAssets) {
  if (url.pathname === '/') {
    sendResponse(res, 200, 'text/html; charset=utf-8', INDEX_HTML);
    return true;
  }
  if (Object.prototype.hasOwnProperty.call(staticFiles, url.pathname)) {
    const cached = staticAssets?.get(url.pathname);
    const asset = cached || {
      type: staticFiles[url.pathname].type,
      content: fs.readFileSync(staticFiles[url.pathname].file, 'utf8'),
    };
    sendResponse(res, 200, asset.type, asset.content);
    return true;
  }
  const roots = workspaceRoots(url, workspaceFallback);
  if (url.pathname === '/api/board' || url.pathname === '/api/repos') {
    serveBoard(res, url, roots);
    return true;
  }
  if (url.pathname === '/api/job') {
    const id = String(url.searchParams.get('id') || '').trim();
    if (!id) {
      sendJson(res, 400, { ok: false, error: 'Missing job id' });
      return true;
    }
    const workspace = resolveSidebarJobRoot(roots, url.searchParams.get('repo'), id);
    if (!workspace) {
      sendJson(res, 404, { ok: false, job_id: id, error: 'Job not found in repository.' });
      return true;
    }
    const detail = readBoardJobDetail(workspace, id);
    sendJson(res, detail.ok ? 200 : 404, detail);
    return true;
  }
  return false;
}

async function handleJobActionRoute(req, res, url, workspaceFallback, action) {
  if (req.method !== 'POST') {
    sendJson(res, 405, { ok: false, error: 'Method Not Allowed' });
    return;
  }
  let body;
  try {
    body = await readJsonBody(req);
  } catch (err) {
    sendJson(res, 400, { ok: false, error: err.message });
    return;
  }
  const id = String(body?.id || body?.jobId || url.searchParams.get('id') || '').trim();
  if (!id) {
    sendJson(res, 400, { ok: false, error: 'Missing job id' });
    return;
  }
  const roots = workspaceRoots(url, workspaceFallback, body?.workspace);
  const repo = body?.repo ?? url.searchParams.get('repo');
  const workspace = resolveSidebarJobRoot(roots, repo, id);
  if (!workspace) {
    sendJson(res, 404, { ok: false, job_id: id, error: 'Job not found in repository.' });
    return;
  }
  const options = { includeFlowRepos: Boolean(repo) };
  const result =
    action === 'delete'
      ? deleteBoardJob(workspace, id, options)
      : await cancelBoardJob(workspace, id, options);
  const status =
    action === 'delete' && !result.ok
      ? result.status === 'running'
        ? 409
        : result.status === null
          ? 404
          : 400
      : 200;
  sendJson(res, status, result);
}

export function startSidecarServer({
  port,
  token,
  workspaceFallback,
  quiet = false,
  webDir,
  reloadAssets,
} = {}) {
  const listenPort =
    port !== undefined ? Number(port) : Number(process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || 0);
  const expectedToken =
    token !== undefined
      ? String(token || '')
      : String(process.env.ANTIGRAVITY_SIDECAR_UI_TOKEN || '');
  const staticFiles = buildStaticFiles(webDir || WEB_DIR);
  const liveReload = reloadAssets ?? process.env.COSPAN_SIDECAR_LIVE_RELOAD === '1';
  let staticAssets = null;
  if (!liveReload) {
    try {
      staticAssets = loadStaticAssets(staticFiles);
    } catch (err) {
      return Promise.reject(err);
    }
  }

  const server = createServer(async (req, res) => {
    try {
      const url = new URL(req.url || '/', `http://${BIND_HOST}`);
      if (!isAuthorizedRequest(req, url, expectedToken)) {
        sendJson(res, 401, { ok: false, error: 'unauthorized' });
        return;
      }
      if (
        req.method === 'GET' &&
        serveGetRoute(res, url, workspaceFallback, staticFiles, staticAssets)
      ) {
        return;
      }
      if (url.pathname === '/api/cancel') {
        await handleJobActionRoute(req, res, url, workspaceFallback, 'cancel');
        return;
      }
      if (url.pathname === '/api/delete') {
        await handleJobActionRoute(req, res, url, workspaceFallback, 'delete');
        return;
      }
      sendJson(res, 404, { ok: false, error: 'Not Found' });
    } catch (err) {
      sendJson(res, 500, { ok: false, error: err?.message || 'Internal server error' });
    }
  });

  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(listenPort, BIND_HOST, () => {
      const addr = server.address();
      const actualPort = typeof addr === 'object' && addr ? addr.port : listenPort;
      if (!quiet) {
        process.stdout.write(`[sidecar] listening on ${BIND_HOST}:${actualPort}\n`);
      }
      resolve({
        server,
        host: BIND_HOST,
        port: actualPort,
        url: `http://${BIND_HOST}:${actualPort}`,
        close: () =>
          new Promise((done) => {
            server.closeAllConnections?.();
            server.close(() => done());
          }),
      });
    });
  });
}

function parseCliPortArg(argv) {
  const idx = argv.indexOf('--port');
  if (idx >= 0 && argv[idx + 1] !== undefined) return Number(argv[idx + 1]);
  return undefined;
}

export async function runSidecarCli(argv = process.argv.slice(2)) {
  const cliPort = parseCliPortArg(argv);
  const started = await startSidecarServer({ port: cliPort });
  const shutdown = () => {
    void started.close().then(() => {
      process.exitCode = 0;
    });
  };
  process.once('SIGTERM', shutdown);
  process.once('SIGINT', shutdown);
  return started;
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  await runSidecarCli(process.argv.slice(2));
}
