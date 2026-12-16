import { readFileSync } from 'node:fs';
import { isAbsolute } from 'node:path';
import { fileURLToPath } from 'node:url';
import { TOOLS, callTool } from '../vendor/cospan/src/mcp/tools.mjs';
import { durationToMs } from '../vendor/cospan/src/runtime/jobs/contract.mjs';

const BIN = fileURLToPath(new URL('../vendor/cospan/bin/cospan.mjs', import.meta.url));
const VERSION = JSON.parse(readFileSync(new URL('./UPSTREAM_PIN.json', import.meta.url), 'utf8')).version;
const UPSTREAM_TO_PUBLIC = new Map([
  ['cospan_send', 'opena2a_subagent_send'],
  ['cospan_wait', 'opena2a_subagent_wait'],
  ['cospan_observe', 'opena2a_subagent_observe'],
  ['cospan_continue', 'opena2a_subagent_continue'],
  ['cospan_result', 'opena2a_subagent_result'],
  ['cospan_cancel', 'opena2a_subagent_cancel'],
  ['cospan_status', 'opena2a_subagent_status'],
  ['cospan_ask', 'opena2a_subagent_ask'],
]);
const PUBLIC_TO_UPSTREAM = new Map([...UPSTREAM_TO_PUBLIC].map(([upstream, name]) => [name, upstream]));
const READ_ONLY = new Set(['cospan_status', 'cospan_observe', 'cospan_result', 'cospan_wait']);
const LAUNCHES = new Set(['cospan_send', 'cospan_continue', 'cospan_ask']);
const PROTOCOL_VERSIONS = ['2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05'];

function rebrand(description) {
  return description.replace(/, or `cospan_flow`/g, '')
    .replace(/cospan_\w+/g, (name) => UPSTREAM_TO_PUBLIC.get(name) || 'OpenA2A subagent')
    .replace(/cospan/g, 'OpenA2A subagent');
}

const publicTools = TOOLS.filter(({ name }) => UPSTREAM_TO_PUBLIC.has(name)).map((tool) => {
  const { name, description, inputSchema } = structuredClone(tool);
  const readOnly = READ_ONLY.has(name);
  for (const property of Object.values(inputSchema.properties)) {
    if (property.description) property.description = rebrand(property.description);
  }
  if (name === 'cospan_wait') {
    inputSchema.properties.timeout.description =
      'Maximum wait duration, e.g. "30s" or "2m", capped at 240 seconds per call.';
  }
  return {
    name: UPSTREAM_TO_PUBLIC.get(name),
    description: name === 'cospan_wait'
      ? 'Collect one or more detached workers. On still_running, wait again or call opena2a_subagent_observe.'
      : rebrand(description),
    inputSchema,
    annotations: { readOnlyHint: readOnly, destructiveHint: !readOnly,
      idempotentHint: readOnly, openWorldHint: !readOnly },
  };
});

function toolError(code, detail) {
  return { isError: true, content: [{ type: 'text', text: JSON.stringify({ error: { code, detail } }) }] };
}

async function executeTool({ name, arguments: args = {} } = {}) {
  const upstream = PUBLIC_TO_UPSTREAM.get(name);
  if (!upstream) throw Object.assign(new Error(`Unknown OpenA2A subagent tool: ${name}`), { code: -32602 });
  const env = { COSPAN_NO_UPDATE_CHECK: '1', COSPAN_BIN: BIN };
  if (LAUNCHES.has(upstream)) {
    const depth = Number(process.env.OPENA2A_SUBAGENT_DEPTH || 0);
    const maxDepth = Number(process.env.OPENA2A_SUBAGENT_MAX_DEPTH || 1);
    if (![depth, maxDepth].every((value) => Number.isSafeInteger(value) && value >= 0)) {
      return toolError('subagent_invalid_depth', 'Delegation depth must be a nonnegative integer.');
    }
    if (depth >= maxDepth) {
      return toolError('subagent_recursion_limit', `Delegation depth ${depth} reached its limit of ${maxDepth}.`);
    }
    env.OPENA2A_SUBAGENT_DEPTH = String(depth + 1);
  }
  if (!isAbsolute(process.env.COSPAN_HOME || '')) {
    return toolError('subagent_home_missing', 'Launch the server with opena2a subagent mcp to set up isolated storage.');
  }
  if (typeof args?.cwd !== 'string' || !isAbsolute(args.cwd)) {
    return toolError('subagent_invalid_cwd', 'Pass the absolute workspace directory as cwd.');
  }
  if (upstream === 'cospan_wait') {
    const cap = Number(process.env.OPENA2A_SUBAGENT_WAIT_CAP_SEC || 240);
    if (!Number.isFinite(cap) || cap <= 0) {
      return toolError('subagent_invalid_wait_cap', 'The wait cap must be positive seconds.');
    }
    const requested = durationToMs(String(args.timeout ?? '20m'));
    if (Number.isNaN(requested) || requested < 0) {
      return toolError('subagent_invalid_timeout', 'Pass a wait duration such as "30s" or "2m".');
    }
    const timeout = `${Math.min(requested, Math.round(Math.min(cap, 240) * 1000))}ms`;
    const result = await callTool(BIN, upstream, { ...args, timeout }, { env });
    // Only translate the upstream-generated status line. The remainder may contain worker output.
    const body = result.content[0];
    body.text = body.text.replace(/^\[cospan_wait exit_code=(\d+) status=(\w+)\]/,
      (_, code, status) => code === '2'
        ? '[opena2a_subagent_wait status=still_running] Call opena2a_subagent_wait or opena2a_subagent_observe again.'
        : `[opena2a_subagent_wait exit_code=${code} status=${status}]`);
    return result;
  }
  return callTool(BIN, upstream, args, { env });
}

const handlers = new Map([
  ['initialize', ({ protocolVersion } = {}) => ({
    protocolVersion: PROTOCOL_VERSIONS.includes(protocolVersion) ? protocolVersion : PROTOCOL_VERSIONS[0],
    capabilities: { tools: {} },
    serverInfo: { name: 'opena2a-subagent', version: VERSION },
    instructions: 'Use opena2a_subagent_send and opena2a_subagent_wait to delegate to detached ' +
      'cross-CLI workers (agy, codex, claude, dsh, grok). Pass the absolute workspace cwd with each call.',
  })],
  ['ping', () => ({})],
  ['tools/list', () => ({ tools: publicTools })],
  ['tools/call', executeTool],
]);

function respond(message, framed) {
  const json = JSON.stringify({ jsonrpc: '2.0', ...message });
  process.stdout.write(framed ? `Content-Length: ${Buffer.byteLength(json)}\r\n\r\n${json}` : `${json}\n`);
}

async function handleRpc(payload, framed) {
  let request;
  try {
    request = JSON.parse(payload);
  } catch {
    respond({ id: null, error: { code: -32700, message: 'Parse error' } }, framed);
    return;
  }
  if (!request || request.jsonrpc !== '2.0' || typeof request.method !== 'string') {
    respond({ id: request?.id ?? null, error: { code: -32600, message: 'Invalid request' } }, framed);
    return;
  }
  if (!Object.hasOwn(request, 'id')) return;
  const { id, method, params } = request;
  try {
    const handler = handlers.get(method);
    if (!handler) throw Object.assign(new Error(`Method not found: ${method}`), { code: -32601 });
    respond({ id, result: await handler(params) }, framed);
  } catch (error) {
    respond({ id, error: { code: Number.isInteger(error.code) ? error.code : -32603, message: error.message } }, framed);
  }
}

if (process.argv.includes('--list-tools')) {
  process.stdout.write(`${JSON.stringify(publicTools, null, 2)}\n`);
} else {
  let buffer = Buffer.alloc(0);
  let inflight = 0;
  let stdinEnded = false;
  const dispatchRpc = (payload, framed) => {
    inflight += 1;
    void handleRpc(payload, framed).finally(() => {
      inflight -= 1;
      if (stdinEnded && inflight === 0) process.exit(0);
    });
  };
  process.stdin.on('data', (chunk) => {
    buffer = Buffer.concat([buffer, chunk]);
    while (buffer.length) {
      const framed = /^Content-(Length|Type):/i.test(buffer.subarray(0, 15).toString());
      const separator = framed ? '\r\n\r\n' : '\n';
      const boundary = buffer.indexOf(separator);
      if (boundary < 0) return;
      const start = framed ? boundary + separator.length : 0;
      const length = framed
        ? Number(/^Content-Length:\s*(\d+)\s*$/im.exec(buffer.subarray(0, boundary).toString())?.[1])
        : boundary;
      if (!Number.isSafeInteger(length)) {
        buffer = buffer.subarray(start);
        dispatchRpc('', framed);
        continue;
      }
      const end = start + length;
      if (buffer.length < end) return;
      const payload = buffer.subarray(start, end).toString().trim();
      buffer = buffer.subarray(end + (framed ? 0 : separator.length));
      if (framed || payload) dispatchRpc(payload, framed);
    }
  });
  process.stdin.on('end', () => {
    stdinEnded = true;
    if (inflight === 0) process.exit(0);
  });
}
