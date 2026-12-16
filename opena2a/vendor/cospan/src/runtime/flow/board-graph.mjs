// Bounded, never-throwing flow graph for the sidebar flow page: trace verdicts plus a static
// token scan of the flow source that predicts stages not reached yet (no AST dependency).
import fs from 'node:fs';
import path from 'node:path';
import { TARGET_MODEL_SHORTCUTS } from '../targets/config.mjs';
import { readTextRetry } from '../jobs/state-lock.mjs';

const MAX_SOURCE_BYTES = 256 * 1024;
const MAX_TRACE_STEPS = 120;
const MAX_PLAN_STAGES = 24;
const MAX_ROSTER = 12;
const SUMMARY_MAX_CHARS = 280;
const PLAN_CACHE_LIMIT = 64;
const KNOWN_TARGETS = new Set(Object.keys(TARGET_MODEL_SHORTCUTS));
const DEFAULT_STAGE = {
  run: 'agent',
  continue: 'agent',
  refine: 'refine',
  orchestrate: 'orchestrate',
  synthesize: 'synthesize',
};
const planCache = new Map();

// --- tokenizer: identifiers, strings, numbers, punctuation; comments skipped ---

const PUNCT_RE = /[()[\]{},.:;=]/u;
const IDENT_RE = /[A-Za-z0-9_$]/u;

function skipComment(src, i) {
  if (src[i] !== '/') return i;
  if (src[i + 1] === '/') {
    const end = src.indexOf('\n', i);
    return end === -1 ? src.length : end;
  }
  if (src[i + 1] === '*') {
    const end = src.indexOf('*/', i + 2);
    return end === -1 ? src.length : end + 2;
  }
  return i;
}

function readString(src, i) {
  const quote = src[i];
  let j = i + 1;
  let value = '';
  while (j < src.length && src[j] !== quote) {
    if (src[j] === '\\') {
      value += src[j + 1] || '';
      j += 2;
      continue;
    }
    value += src[j];
    j += 1;
  }
  return {
    token: { t: 'str', v: quote === '`' && value.includes('${') ? null : value },
    end: j + 1,
  };
}

function readWord(src, i) {
  let j = i;
  while (j < src.length && IDENT_RE.test(src[j])) j += 1;
  const word = src.slice(i, j);
  return { token: { t: /^\d/u.test(word) ? 'num' : 'id', v: word }, end: j };
}

export function tokenizeFlowSource(src) {
  const tokens = [];
  let i = 0;
  while (i < src.length) {
    const afterComment = skipComment(src, i);
    if (afterComment !== i) {
      i = afterComment;
      continue;
    }
    const ch = src[i];
    if (ch === '"' || ch === "'" || ch === '`') {
      const { token, end } = readString(src, i);
      tokens.push(token);
      i = end;
    } else if (IDENT_RE.test(ch)) {
      const { token, end } = readWord(src, i);
      tokens.push(token);
      i = end;
    } else {
      if (PUNCT_RE.test(ch)) tokens.push({ t: 'p', v: ch });
      i += 1;
    }
  }
  return tokens;
}

// --- token helpers ---

const isP = (tok, v) => Boolean(tok) && tok.t === 'p' && tok.v === v;
const isId = (tok, v) => Boolean(tok) && tok.t === 'id' && (v === undefined || tok.v === v);
const CLOSER = { '(': ')', '[': ']', '{': '}' };

function matchClose(tokens, openIdx) {
  const open = tokens[openIdx]?.v;
  const close = CLOSER[open];
  if (!close) return -1;
  let depth = 0;
  for (let i = openIdx; i < tokens.length; i += 1) {
    if (tokens[i].t !== 'p') continue;
    if (tokens[i].v === open) depth += 1;
    else if (tokens[i].v === close) depth -= 1;
    if (depth === 0) return i;
  }
  return -1;
}

// Splits (open, close) exclusive into top-level comma-separated [start, end) ranges.
function splitTopLevel(tokens, open, close) {
  const parts = [];
  let start = open + 1;
  let depth = 0;
  for (let i = open + 1; i < close; i += 1) {
    const tok = tokens[i];
    if (tok.t !== 'p') continue;
    if (tok.v === '(' || tok.v === '[' || tok.v === '{') depth += 1;
    else if (tok.v === ')' || tok.v === ']' || tok.v === '}') depth -= 1;
    else if (tok.v === ',' && depth === 0) {
      parts.push([start, i]);
      start = i + 1;
    }
  }
  if (start < close) parts.push([start, close]);
  return parts;
}

// Reads `{ key: value, ... }` top-level entries as raw token ranges keyed by name.
function readObjectEntries(tokens, [start, end]) {
  const entries = new Map();
  if (!isP(tokens[start], '{')) return entries;
  const close = matchClose(tokens, start);
  if (close === -1 || close >= end) return entries;
  for (const [s, e] of splitTopLevel(tokens, start, close)) {
    const keyTok = tokens[s];
    if (!keyTok || (keyTok.t !== 'id' && keyTok.t !== 'str')) continue;
    if (isP(tokens[s + 1], ':')) entries.set(keyTok.v, [s + 2, e]);
    else if (s + 1 === e) entries.set(keyTok.v, [s, e]);
  }
  return entries;
}

function literalOf(tokens, range) {
  if (!range || range[1] - range[0] !== 1) return undefined;
  const tok = tokens[range[0]];
  if (tok.t === 'str') return tok.v;
  if (tok.t === 'num') return Number(tok.v);
  if (isId(tok, 'true')) return true;
  if (isId(tok, 'false')) return false;
  return undefined;
}

function identOf(tokens, range) {
  if (!range) return null;
  const tok = tokens[range[0]];
  return isId(tok) ? tok.v : null;
}

function lastStringIn(tokens, [start, end]) {
  for (let i = end - 1; i >= start; i -= 1) {
    if (tokens[i].t === 'str' && tokens[i].v) return tokens[i].v;
  }
  return null;
}

// --- agent presets ---

function presetFromSpec(spec, opts) {
  const raw = String(spec || '').trim();
  const slash = raw.indexOf('/');
  let target = slash === -1 ? raw : raw.slice(0, slash);
  let model = slash === -1 ? null : raw.slice(slash + 1) || null;
  if (!KNOWN_TARGETS.has(target)) {
    model = raw || null;
    target = null;
  }
  return {
    target,
    model,
    role: opts.role ?? null,
    effort: opts.effort ?? null,
    readonly: Boolean(opts.readonly),
  };
}

function parseAgentCall(tokens, openIdx) {
  const close = matchClose(tokens, openIdx);
  if (close === -1) return null;
  const args = splitTopLevel(tokens, openIdx, close);
  if (!args.length) return null;
  const opts = args[1] ? readObjectEntries(tokens, args[1]) : new Map();
  const pick = (key) => {
    const value = literalOf(tokens, opts.get(key));
    return typeof value === 'string' || typeof value === 'boolean' ? value : null;
  };
  return presetFromSpec(lastStringIn(tokens, args[0]), {
    role: pick('role'),
    effort: pick('effort'),
    readonly: pick('readonly'),
  });
}

function collectAgentBindings(tokens) {
  const agents = new Map();
  for (let i = 0; i + 3 < tokens.length; i += 1) {
    if (!isId(tokens[i]) || !isP(tokens[i + 1], '=')) continue;
    if (!isId(tokens[i + 2], 'agent') || !isP(tokens[i + 3], '(')) continue;
    const preset = parseAgentCall(tokens, i + 3);
    if (preset) agents.set(tokens[i].v, preset);
  }
  return agents;
}

// --- call sites ---

function stageOption(tokens, entries, kind) {
  if (!entries.has('stage')) return DEFAULT_STAGE[kind];
  const value = literalOf(tokens, entries.get('stage'));
  return typeof value === 'string' && value ? value : null;
}

function receiverOf(tokens, dotIdx) {
  const prev = tokens[dotIdx - 1];
  if (isId(prev)) return { name: prev.v };
  if (!isP(prev, ')')) return null;
  for (let i = dotIdx - 2; i >= 1; i -= 1) {
    if (!isP(tokens[i], '(') || matchClose(tokens, i) !== dotIdx - 1) continue;
    return isId(tokens[i - 1], 'agent') ? { preset: parseAgentCall(tokens, i) } : null;
  }
  return null;
}

function methodCall(tokens, i) {
  const method = tokens[i + 1]?.v;
  if (method !== 'run' && method !== 'continue') return null;
  if (!isP(tokens[i + 2], '(')) return null;
  const receiver = receiverOf(tokens, i);
  if (!receiver) return null;
  const close = matchClose(tokens, i + 2);
  if (close === -1) return null;
  const args = splitTopLevel(tokens, i + 2, close);
  const opts = args[1] ? readObjectEntries(tokens, args[1]) : new Map();
  return {
    kind: method,
    pos: i,
    end: close,
    stage: stageOption(tokens, opts, method),
    receiver,
  };
}

function rosterEntries(tokens, range, agents) {
  const roster = [];
  for (const [name, valueRange] of readObjectEntries(tokens, range)) {
    let agentName = identOf(tokens, valueRange);
    if (isP(tokens[valueRange[0]], '{')) {
      agentName = identOf(tokens, readObjectEntries(tokens, valueRange).get('agent'));
    }
    roster.push({ name, agent: agents.get(agentName) || null });
    if (roster.length >= MAX_ROSTER) break;
  }
  return roster;
}

function listIdents(tokens, range) {
  if (!range || !isP(tokens[range[0]], '[')) return [];
  const close = matchClose(tokens, range[0]);
  if (close === -1) return [];
  return splitTopLevel(tokens, range[0], close).map((part) => identOf(tokens, part));
}

function primitiveCall(tokens, i, agents) {
  const kind = tokens[i].v;
  const close = matchClose(tokens, i + 1);
  if (close === -1) return null;
  const args = splitTopLevel(tokens, i + 1, close);
  const opts = args[1] ? readObjectEntries(tokens, args[1]) : new Map();
  const call = { kind, pos: i, end: close, stage: stageOption(tokens, opts, kind) };
  if (kind === 'refine') {
    const max = literalOf(tokens, opts.get('maxRounds'));
    call.max = Number.isInteger(max) ? max : opts.has('maxRounds') ? null : 2;
    call.evaluator = agents.get(identOf(tokens, opts.get('evaluator'))) || null;
    call.session = args[0] ? identOf(tokens, args[0]) : null;
  } else if (kind === 'orchestrate') {
    call.lead = agents.get(identOf(tokens, opts.get('lead'))) || null;
    call.roster = opts.has('workers') ? rosterEntries(tokens, opts.get('workers'), agents) : [];
  } else {
    call.analysts = listIdents(tokens, opts.get('agents')).map((n) => agents.get(n) || null);
    call.synthesizer = agents.get(identOf(tokens, opts.get('synthesizer'))) || null;
  }
  return call;
}

function parallelRegions(tokens) {
  const regions = [];
  for (let i = 0; i + 4 < tokens.length; i += 1) {
    if (!isId(tokens[i], 'Promise') || !isP(tokens[i + 1], '.')) continue;
    const method = tokens[i + 2]?.v;
    if (method !== 'all' && method !== 'allSettled') continue;
    if (!isP(tokens[i + 3], '(')) continue;
    const close = matchClose(tokens, i + 3);
    if (close !== -1) regions.push({ pos: i, start: i + 3, end: close });
  }
  return regions;
}

function collectCalls(tokens, agents) {
  const calls = [];
  for (let i = 0; i + 2 < tokens.length; i += 1) {
    const tok = tokens[i];
    let call = null;
    if (isP(tok, '.') && isId(tokens[i + 1])) call = methodCall(tokens, i);
    else if (isId(tok) && DEFAULT_STAGE[tok.v] && tok.v !== 'run' && tok.v !== 'continue') {
      if (isP(tokens[i + 1], '(') && !isP(tokens[i - 1], '.')) {
        call = primitiveCall(tokens, i, agents);
      }
    }
    if (call && call.stage) calls.push(call);
  }
  return calls;
}

// --- session tracking: which agent (and origin stage) a session variable belongs to ---

function assignedNames(tokens, callPos) {
  let i = callPos - 1;
  if (isId(tokens[i], 'await')) i -= 1;
  if (!isP(tokens[i], '=')) return null;
  const lhs = tokens[i - 1];
  if (isId(lhs)) return [lhs.v];
  if (!isP(lhs, ']')) return null;
  const names = [];
  for (let j = i - 2; j >= 0 && !isP(tokens[j], '['); j -= 1) {
    if (isId(tokens[j])) names.unshift(tokens[j].v);
    else if (!isP(tokens[j], ',')) return null;
  }
  return names;
}

function sessionInfo(call, agents, sessions) {
  if (call.kind === 'run') {
    const preset = call.receiver.preset || agents.get(call.receiver.name) || null;
    return { agent: preset, origin: call.stage };
  }
  if (call.kind === 'orchestrate') return { agent: call.lead, origin: call.stage };
  if (call.kind === 'continue') return sessions.get(call.receiver.name) || null;
  if (call.kind === 'refine') return sessions.get(call.session) || null;
  return null;
}

function bindRegion(tokens, region, calls, sessions) {
  const names = assignedNames(tokens, region.pos);
  const listOpen = region.start + 1;
  if (!names || names.length < 2 || !isP(tokens[listOpen], '[')) return;
  const parts = splitTopLevel(tokens, listOpen, matchClose(tokens, listOpen));
  parts.forEach(([s, e], idx) => {
    const inner = calls.find((c) => c.pos >= s && c.pos < e && c.info);
    if (inner && names[idx]) sessions.set(names[idx], inner.info);
  });
}

// Walks calls in source order; `[a, b] = await Promise.all([...])` binds once the region closes.
function trackSessions(tokens, calls, regions, agents) {
  const sessions = new Map();
  const pending = [...regions].sort((a, b) => a.end - b.end);
  for (const call of calls) {
    while (pending.length && pending[0].end < call.pos) {
      bindRegion(tokens, pending.shift(), calls, sessions);
    }
    call.info = sessionInfo(call, agents, sessions);
    const names = assignedNames(tokens, call.pos);
    if (names?.length === 1 && call.info) sessions.set(names[0], call.info);
  }
}

// For `x.run(...)` the call token is the `.`; step back over the receiver for assignment checks.
function callStartPos(tokens, call) {
  if (call.kind !== 'run' && call.kind !== 'continue') return call.pos;
  if (isId(tokens[call.pos - 1])) return call.pos - 1;
  for (let i = call.pos - 2; i >= 1; i -= 1) {
    if (isP(tokens[i], '(') && matchClose(tokens, i) === call.pos - 1) return i - 1;
  }
  return call.pos;
}

function toPlanStage(call) {
  const base = { name: call.stage, kind: call.kind };
  if (call.kind === 'run') return { ...base, agent: call.info?.agent || null };
  if (call.kind === 'continue') {
    return { ...base, agent: call.info?.agent || null, from: call.info?.origin || null };
  }
  if (call.kind === 'refine') {
    return {
      ...base,
      max: call.max,
      evaluator: call.evaluator,
      fixer: call.info?.agent || null,
    };
  }
  if (call.kind === 'orchestrate') return { ...base, lead: call.lead, roster: call.roster };
  return { ...base, analysts: call.analysts, synthesizer: call.synthesizer };
}

export function scanFlowPlan(source) {
  const tokens = tokenizeFlowSource(String(source || ''));
  const agents = collectAgentBindings(tokens);
  const calls = collectCalls(tokens, agents);
  for (const call of calls) call.pos = callStartPos(tokens, call);
  calls.sort((a, b) => a.pos - b.pos);
  const regions = parallelRegions(tokens);
  trackSessions(tokens, calls, regions, agents);

  const tiers = [];
  const seen = new Set();
  const regionTier = new Map();
  for (const call of calls) {
    if (seen.has(call.stage) || seen.size >= MAX_PLAN_STAGES) continue;
    seen.add(call.stage);
    const region = regions.find((r) => call.pos > r.start && call.pos < r.end);
    const stage = toPlanStage(call);
    if (region && regionTier.has(region)) regionTier.get(region).push(stage);
    else {
      const tier = [stage];
      tiers.push(tier);
      if (region) regionTier.set(region, tier);
    }
  }
  return tiers.length ? tiers : null;
}

function readFlowPlan(flowFile) {
  if (!flowFile) return null;
  try {
    const stat = fs.statSync(flowFile);
    if (!stat.isFile() || stat.size > MAX_SOURCE_BYTES) return null;
    const cached = planCache.get(flowFile);
    if (cached && cached.mtimeMs === stat.mtimeMs && cached.size === stat.size) return cached.plan;
    const plan = scanFlowPlan(fs.readFileSync(flowFile, 'utf8'));
    // Clear at 64 entries instead of LRU; revisit if a sidecar opens >64 distinct flows.
    if (planCache.size >= PLAN_CACHE_LIMIT) planCache.clear();
    planCache.set(flowFile, { mtimeMs: stat.mtimeMs, size: stat.size, plan });
    return plan;
  } catch {
    return null;
  }
}

function clip(text, max) {
  const s = String(text || '').trim();
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

function readTraceSteps(traceFile) {
  try {
    const parsed = JSON.parse(readTextRetry(traceFile));
    const steps = Array.isArray(parsed?.steps) ? parsed.steps : [];
    return steps.slice(-MAX_TRACE_STEPS).map((s) => ({
      stage: s.stage ? String(s.stage) : null,
      role: s.role || null,
      job_id: s.jobId || null,
      status: s.status || null,
      verdict: s.verdict || null,
      summary: clip(s.summary, SUMMARY_MAX_CHARS),
    }));
  } catch {
    return [];
  }
}

// Never throws: a missing flow file or trace just yields `plan: null` / `steps: []`.
export function readFlowGraph({ job, spec }) {
  const jobsDir = job?.spec_file ? path.dirname(job.spec_file) : null;
  return {
    name: spec?.flow_name || job?.model || null,
    plan: readFlowPlan(spec?.flow_file || null),
    steps: jobsDir ? readTraceSteps(path.join(jobsDir, `${job.id}.trace.json`)) : [],
  };
}
