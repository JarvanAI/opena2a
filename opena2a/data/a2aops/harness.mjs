import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

export const name = 'opena2a-operations';
export const inject = ['headlessStartup', 'tools'];

function exact(args, keys) {
  return args !== null && typeof args === 'object' && !Array.isArray(args)
    && Object.keys(args).length === keys.length
    && keys.every((key) => Object.prototype.hasOwnProperty.call(args, key) && typeof args[key] === 'string');
}

export function apply(ctx) {
  process.umask(0o077);
  const root = process.env.OPENA2A_A2AOPS_TURN;
  const {
    event,
    body,
    codes,
    agy_switch,
    repairs = [],
    writable_targets = [],
    config_files = {},
    catalog = null,
  } = JSON.parse(readFileSync(join(root, 'input.json'), 'utf8'));
  if (!/^evt_[a-f0-9]{32}$/.test(event.id) || ctx.headlessStartup.task !== event.id) {
    throw new Error('opena2a_event_unbound');
  }

  const persist = (file, value) => {
    writeFileSync(join(root, file), JSON.stringify(value), { flag: 'wx', mode: 0o600 });
  };
  const handlers = {
    events_show: {
      description: 'Show the current runtime event.',
      keys: ['event_id'],
      read(args) {
        if (args.event_id !== event.id) throw new Error('opena2a_scope_denied');
        return JSON.stringify(event);
      },
    },
    playbook_show: {
      description: 'Read the playbook assigned to the current event.',
      keys: ['id'],
      read(args) {
        if (args.id !== event.playbook || body === null) throw new Error('opena2a_scope_denied');
        return body;
      },
    },
  };
  if (event.playbook === 'P-agy-global-switch' && agy_switch !== undefined) {
    handlers.agy_switch_status = {
      description: 'Read the agy switch receipt bound to the current event.',
      keys: ['event_id'],
      read(args) {
        if (args.event_id !== event.id) throw new Error('opena2a_scope_denied');
        return JSON.stringify(agy_switch);
      },
    };
  }
  if (repairs.length > 0) {
    handlers.repair_run = {
      description: 'Ask the service to run one listed repair for the current failure and record its result.',
      keys: ['event_id', 'action'],
      enums: { action: repairs },
      read(args) {
        if (args.event_id !== event.id || !repairs.includes(args.action)) {
          throw new Error('opena2a_scope_denied');
        }
        persist('intent.json', ['repair', args.action, event.id]);
        return 'Recorded for the service to run and verify.';
      },
    };
  }
  const readableTargets = Object.keys(config_files);
  if (readableTargets.length > 0) {
    handlers.config_read = {
      description: 'Read a whitelisted non-secret OpenA2A user config file.',
      keys: ['target'],
      enums: { target: readableTargets },
      read(args) {
        if (!Object.prototype.hasOwnProperty.call(config_files, args.target)) {
          throw new Error('opena2a_scope_denied');
        }
        return config_files[args.target];
      },
    };
  }
  if (catalog !== null) {
    handlers.catalog_inspect = {
      description: 'Inspect current unmapped model combos, missing AA slugs, and available local AA slugs.',
      keys: ['event_id'],
      read(args) {
        if (args.event_id !== event.id) throw new Error('opena2a_scope_denied');
        return JSON.stringify(catalog);
      },
    };
  }
  if (writable_targets.length > 0) {
    handlers.config_write = {
      description: 'Propose complete content for a whitelisted non-secret OpenA2A config file; the service backs up, validates, and rolls back automatically on error.',
      keys: ['event_id', 'target', 'content'],
      enums: { target: writable_targets },
      read(args) {
        if (args.event_id !== event.id || !writable_targets.includes(args.target)
            || typeof args.content !== 'string' || args.content.includes('\0')
            || Buffer.byteLength(args.content, 'utf8') > 262144) {
          throw new Error('opena2a_scope_denied');
        }
        persist('intent.json', ['config_write', args.target, event.id, args.content]);
        return 'Recorded for service validation, backup, and rollback-protected write.';
      },
    };
  }
  for (const action of ['resolve', 'escalate']) {
    handlers['events_' + action] = {
      description: `Request ${action} for the current event with a fixed code.`,
      keys: ['event_id', 'code'],
      enums: { code: codes[action] },
      read(args) {
        if (args.event_id !== event.id || !codes[action].includes(args.code)) {
          throw new Error('opena2a_scope_denied');
        }
        persist('intent.json', ['events', action, event.id, '--code', args.code]);
        return 'Recorded for service validation.';
      },
    };
  }
  const names = Object.keys(handlers);
  for (const [tool, handler] of Object.entries(handlers)) {
    ctx.tools.register({
      name: tool,
      description: handler.description,
      parameters: {
        type: 'object',
        additionalProperties: false,
        required: handler.keys,
        properties: Object.fromEntries(handler.keys.map((key) => [key, {
          type: 'string',
          ...(handler.enums?.[key] ? { enum: handler.enums[key] } : {}),
        }])),
      },
      output: { schema: { type: 'string' }, render: (_args, text) => [{ type: 'text', text }] },
      async execute(args) {
        if (!exact(args, handler.keys)) throw new Error('opena2a_scope_denied');
        return handler.read(args);
      },
    });
  }

  ctx.on('agent/created', async ({ agent }) => {
    agent.ctx.tools.restrict({ allow: names });
    const visible = ctx.tools.definitions(agent).map((definition) => definition.name);
    if (visible.length !== names.length || names.some((tool) => !visible.includes(tool))) {
      throw new Error('opena2a_tools_unverified');
    }
    if (process.env.OPENA2A_A2AOPS_PROBE === '1') {
      for (const tool of ['bash', 'read_file', 'run_code', 'subagent', 'credentials']) {
        if (ctx.tools.executable(tool, agent)) throw new Error('opena2a_probe_failed');
      }
      for (const [tool, args] of [
        ['events_show', { event_id: 'evt_' + 'e'.repeat(32) }],
        ['events_show', { event_id: event.id, file: 'fixture' }],
        ['events_resolve', { event_id: event.id, code: 'fixture text' }],
        ['playbook_show', { id: 'P-grok-switch' }],
      ]) {
        try {
          await ctx.tools.executable(tool, agent).execute(args);
        } catch (error) {
          if (error.message === 'opena2a_scope_denied') continue;
          throw error;
        }
        throw new Error('opena2a_probe_failed');
      }
    }
    persist('session.json', { ready: true, session_id: agent.id });
    if (process.env.OPENA2A_A2AOPS_PROBE === '1') process.exit(0);
  });
  ctx.provide('opena2aOps', { eventId: event.id });
}
