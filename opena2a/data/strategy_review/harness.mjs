import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

export const name = 'opena2a-strategy-review';
export const inject = ['headlessStartup', 'tools'];

const tool = 'submit_strategy_review';
const denied = 'opena2a_scope_denied';
const verdicts = ['ok', 'needs_human', 'suspect_regression'];
const severities = ['info', 'warn', 'high'];
const categories = ['regression', 'protected_rule', 'expectation_violation', 'coverage_gap', 'truncation', 'other'];
const scope = '[a-z0-9_+./,-]{1,64}';
const rule = 'R-[a-z][a-z0-9-]{0,47}';
const findingFields = {
  severity: { type: 'string', enum: severities },
  category: { type: 'string', enum: categories },
  scope: { type: 'string', pattern: '^' + scope + '$' },
  rule_id: { type: ['string', 'null'], pattern: '^' + rule + '$' },
  message: { type: 'string', minLength: 1, maxLength: 140 },
};
const fields = {
  verdict: { type: 'string', enum: verdicts },
  summary: { type: 'string', minLength: 1, maxLength: 160 },
  findings: { type: 'array', maxItems: 5, items: objectSchema(findingFields) },
};

function objectSchema(properties) {
  return { type: 'object', additionalProperties: false, required: Object.keys(properties), properties };
}

function exact(value, properties) {
  const keys = Object.keys(properties);
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}

function line(value, limit) {
  return typeof value === 'string' && Boolean(value.trim()) && [...value].length <= limit
    && !/[\p{Other}\p{Separator}]/u.test(value.replaceAll(' ', ''));
}

function matches(value, pattern) {
  return typeof value === 'string' && new RegExp('^(?:' + pattern + ')$(?![\\s\\S])').test(value);
}

function validFinding(finding) {
  return exact(finding, findingFields) && severities.includes(finding.severity)
    && categories.includes(finding.category) && matches(finding.scope, scope)
    && (finding.rule_id === null || matches(finding.rule_id, rule)) && line(finding.message, 140);
}

export function apply(ctx) {
  process.umask(0o077);
  const root = process.env.OPENA2A_STRATEGY_REVIEW_TURN;
  const probe = process.env.OPENA2A_STRATEGY_REVIEW_PROBE === '1';
  if (ctx.headlessStartup.task !== name || ctx.headlessStartup.sessionId !== undefined) {
    throw new Error(denied);
  }
  const task = readFileSync(join(root, 'input.json'), 'utf8');
  if (JSON.parse(task).schema !== 'opena2a.strategy_diff.v1') throw new Error(denied);
  const persist = (file, value) => {
    writeFileSync(join(root, file), JSON.stringify(value), { flag: 'wx', mode: 0o600 });
  };

  ctx.tools.register({
    name: tool,
    description: 'Record one advisory strategy review.',
    parameters: objectSchema(fields),
    output: { schema: { type: 'string' }, render: (_args, text) => [{ type: 'text', text }] },
    async execute(args) {
      if (!exact(args, fields) || !verdicts.includes(args.verdict) || !line(args.summary, 160)
          || !Array.isArray(args.findings) || args.findings.length > 5 || !args.findings.every(validFinding)) {
        throw new Error(denied);
      }
      try {
        persist('review.json', args);
      } catch (error) {
        if (error.code === 'EEXIST') throw new Error(denied);
        throw error;
      }
      return 'Recorded. Reply OK.';
    },
  });

  ctx.on('agent/created', async ({ agent }) => {
    try {
      agent.ctx.tools.restrict({ allow: [tool] });
      const definitions = ctx.tools.definitions(agent);
      if (definitions.length !== 1 || definitions[0].name !== tool) throw new Error(denied);
      if (probe) {
        for (const blocked of ['bash', 'read_file', 'run_code', 'subagent', 'credentials']) {
          if (ctx.tools.executable(blocked, agent)) throw new Error(denied);
        }
        const good = { verdict: 'ok', summary: 'Fixture', findings: [] };
        for (const bad of [{ ...good, verdict: 'unknown' }, { ...good, summary: 'x'.repeat(161) }, { ...good, file: 'fixture' }]) {
          try {
            await ctx.tools.executable(tool, agent).execute(bad);
          } catch (error) {
            if (error.message === denied) continue;
            throw error;
          }
          throw new Error(denied);
        }
      }
      persist('session.json', { ready: true, session_id: agent.id });
    } catch {
      // A failed tool restriction must terminate before the headless inference loop.
      process.exit(1);
    }
    if (probe) process.exit(0);
  });

  ctx.provide('opena2aStrategyReview', { task });
}
