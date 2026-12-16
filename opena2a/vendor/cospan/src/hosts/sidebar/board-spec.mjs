import fs from 'node:fs';
import { readTextRetry } from '../../runtime/jobs/state-lock.mjs';
import { excerpt } from '../../runtime/observation.mjs';

const PROMPT_PREVIEW_BYTES = 260;
const metadata = new WeakMap();

export function extractCleanTaskPrompt(rawPrompt) {
  const text = String(rawPrompt || '').trim();
  if (!text) return '';
  const taskTag = '\n\n[Task]\n';
  const taskIdx = text.indexOf(taskTag);
  if (taskIdx !== -1 && text.startsWith('[cospan delegation context]')) {
    return text.slice(taskIdx + taskTag.length).trim();
  }
  const followPrefix = /^\[cospan follow-up \|[^\]]*\]\s*/u;
  if (followPrefix.test(text)) {
    return text.replace(followPrefix, '').trim();
  }
  const mdTaskIdx = text.indexOf('## Task\n');
  if (mdTaskIdx !== -1 && mdTaskIdx < 600) {
    return text.slice(mdTaskIdx + '## Task\n'.length).trim();
  }
  return text;
}

function normalizeWhitespacePreview(rawPrompt, byteLimit) {
  const cleaned = extractCleanTaskPrompt(rawPrompt);
  const lines = cleaned
    .split(/\r?\n/u)
    .map((l) => l.trim())
    .filter(Boolean);
  for (const line of lines) {
    if (/^#+\s*(?:context|background|task|goal|summary|背景|任务|目标)\s*$/iu.test(line)) {
      continue;
    }
    const plain = line.replace(/^#+\s*/u, '').trim();
    if (plain.length > 1) return excerpt(plain, byteLimit).text;
  }
  const collapsed = cleaned.replace(/\s+/g, ' ').trim();
  return collapsed ? excerpt(collapsed, byteLimit).text : '';
}

// Carry only still-referenced files into the next snapshot. New headers lazily validate the
// spec version once; polls of the same headers need neither a stat nor a read.
export function inheritBoardSpecs(jobs, previous) {
  if (!previous?.length) return;
  const byFile = new Map();
  for (const old of previous) {
    const entry = metadata.get(old);
    if (entry) byFile.set(old.spec_file, entry);
  }
  for (const job of jobs) {
    const entry = byFile.get(job.spec_file);
    if (entry) metadata.set(job, { ...entry, checked: false });
  }
}

export function boardSpecMeta(job) {
  if (!job.spec_file) return null;
  const cached = metadata.get(job);
  if (cached?.checked) return cached.meta;
  try {
    const stat = fs.statSync(job.spec_file, { throwIfNoEntry: false });
    const version = stat ? `${stat.ino}:${stat.size}:${stat.mtimeMs}:${stat.ctimeMs}` : null;
    if (cached && cached.version === version) {
      cached.checked = true;
      return cached.meta;
    }
    const meta = stat ? readSpecMeta(job.spec_file) : null;
    metadata.set(job, { checked: true, version, meta });
    return meta;
  } catch {
    return null;
  }
}

function readSpecMeta(file) {
  let spec;
  try {
    spec = JSON.parse(readTextRetry(file));
  } catch (error) {
    if (error instanceof SyntaxError || error.code === 'ENOENT') return null;
    throw error;
  }
  if (!spec) return null;
  return {
    caller_host: spec.caller_host || null,
    caller_session_id: spec.caller_session_id || null,
    prompt_preview: normalizeWhitespacePreview(spec.prompt || '', PROMPT_PREVIEW_BYTES),
  };
}

export function callerSessionFor(job) {
  return job.caller_session_id || boardSpecMeta(job)?.caller_session_id || null;
}
