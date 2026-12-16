import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { StringDecoder } from 'node:string_decoder';

export function validateToolCwd(rawCwd) {
  if (rawCwd === undefined || rawCwd === null || String(rawCwd).trim() === '') {
    return {
      ok: false,
      error: 'Missing required `cwd`: pass an existing workspace/repository directory.',
    };
  }
  const resolved = path.resolve(String(rawCwd).trim());
  let stat;
  try {
    stat = fs.statSync(resolved);
  } catch {
    return { ok: false, error: `Invalid \`cwd\`: directory does not exist (${resolved}).` };
  }
  if (!stat.isDirectory()) {
    return { ok: false, error: `Invalid \`cwd\`: path is not a directory (${resolved}).` };
  }
  return { ok: true, cwd: resolved };
}

export function runCliAsync(cospanBin, cliArgs, { cwd, stdinText = null, env = null }) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [cospanBin, ...cliArgs], {
      cwd,
      env: env ? { ...process.env, ...env } : process.env,
      windowsHide: true,
      stdio: [stdinText !== null ? 'pipe' : 'ignore', 'pipe', 'pipe'],
    });
    const outDec = new StringDecoder('utf8');
    const errDec = new StringDecoder('utf8');
    let stdout = '';
    let stderr = '';
    if (stdinText !== null && child.stdin) {
      child.stdin.on('error', () => {});
      child.stdin.end(stdinText, 'utf8');
    }
    child.stdout.on('data', (chunk) => {
      stdout += outDec.write(chunk);
    });
    child.stderr.on('data', (chunk) => {
      stderr += errDec.write(chunk);
    });
    child.once('error', (err) => {
      stdout += outDec.end();
      stderr += errDec.end();
      resolve({ exitCode: 1, stdout, stderr: `${stderr}\n${err.message}`.trim() });
    });
    child.once('close', (code) => {
      stdout += outDec.end();
      stderr += errDec.end();
      resolve({ exitCode: code ?? 1, stdout, stderr });
    });
  });
}

export function formatTextOutcome(res, isError) {
  const content = [{ type: 'text', text: (res.stdout || res.stderr).trim() }];
  if (res.stdout && res.stderr) {
    const notice = res.stderr
      .split('\n')
      .find((line) => line.startsWith('[cospan] update available:'));
    if (notice) content.push({ type: 'text', text: notice.trim() });
  }
  return { isError, content };
}
