// Run with Playwright and its Chromium installed. An optional first argument saves screenshots.
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { mkdir } = require('node:fs/promises');
const { resolve } = require('node:path');
const { createInterface } = require('node:readline');
const { chromium } = require('playwright');

const now = Date.now();
const at = hours => new Date(now + hours * 3600000).toISOString();
const scenarios = [
  { status: 'exhausts_before_reset', used: 55, reset: 5, out: 1.5, rate: 30, text: /约 1.5 小时后用完，重置前 3.5 小时/ },
  { status: 'lasts_to_reset', used: 24, reset: 4, out: 19, rate: 4, unused: 60, text: /到重置时约剩 60%/ },
  { status: 'exhausted', used: 100, reset: 3, text: /已用完/ },
  { status: 'idle', used: 32, reset: 6, rate: 0, text: /近期用量持平/ },
  { status: 'insufficient', used: 10, reset: 1, text: /样本不足/ },
  { status: 'reset_passed', used: 73, reset: -1, text: /重置时间已到/ },
];
const rows = scenarios.map(({ status, used, reset, out, rate, unused }, index) => ({
  account: '<fixture-' + (index + 1) + '>',
  agent: 'codex',
  pool: 'default',
  period: '5h',
  status: 'ok',
  flags: [],
  observed_at: at(status === 'reset_passed' ? -1.5 : 0),
  source: 'fixture-source',
  resets_at: at(reset),
  used_percent: used,
  remaining_percent: 100 - used,
  history: {
    idle: [[at(-2), used], [at(-1), used], [at(0), used]],
    insufficient: [[at(-1 / 6), used / 2], [at(0), used]],
    reset_passed: [[at(-2), used / 2], [at(-1.5), used]],
  }[status] || [[at(-2), used / 2], [at(-1), used * 0.75], [at(0), used]],
  forecast: {
    status,
    exhausts_at: out == null ? null : at(out),
    rate_per_hour: rate ?? null,
    unused_at_reset: unused ?? null,
    basis_minutes: 120,
    sample_count: 3,
  },
}));
rows.push({
  ...rows[0],
  period: 'weekly',
  forecast: { ...rows[0].forecast, rate_per_hour: 18, exhausts_at: at(2.5) },
});
rows.push({
  ...rows[0],
  account: '<fixture-unknown>',
  resets_at: null,
  history: [[at(0), rows[0].used_percent]],
  forecast: { ...rows[0].forecast, status: 'exhausts' },
});
const fixture = {
  rows, sources: { 'fixture-source': { at: at(0), ok: true } },
  balances: [], reset_credits: [], account_labels: { '<fixture-1>': '示例账号一' },
};

async function main() {
  const evidence = process.argv[2] && resolve(process.argv[2]);
  if (evidence) await mkdir(evidence, { recursive: true });
  const server = spawn('python3', ['-u', '-c', `
import json, sys
from opena2a import server
fixture = json.load(sys.stdin)
server._read_quota = lambda: fixture
with server.create_server({}, port=0) as httpd:
    print(httpd.server_port)
    httpd.serve_forever()
`], { cwd: resolve(__dirname, '..'), stdio: ['pipe', 'pipe', 'inherit'] });
  const output = createInterface({ input: server.stdout });
  server.stdin.end(JSON.stringify(fixture));
  try {
    const port = await new Promise((resolve, reject) => {
      output.once('line', line => resolve(Number(line)));
      server.once('exit', code => reject(new Error('Fixture server exited: ' + code)));
      server.once('error', reject);
    });
    const browser = await chromium.launch();
    try {
      for (const [width, colorScheme] of [[1280, 'light'], [390, 'dark'], [390, 'light'], [1280, 'dark']]) {
        const page = await browser.newPage({ viewport: { width, height: 960 }, colorScheme, timezoneId: 'UTC' });
        await page.clock.setFixedTime(now);
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        page.on('console', message => {
          if (message.type() === 'error') errors.push(message.text());
        });
        await page.addInitScript(() => {
          window.cspViolations = [];
          document.addEventListener('securitypolicyviolation', event => {
            window.cspViolations.push(event.violatedDirective);
          });
        });
        const response = await page.goto('http://127.0.0.1:' + port + '/quota');
        assert.equal(response.headers()['content-security-policy'], "default-src 'self'");
        await page.locator('.quota-window').first().waitFor();
        const summary = await page.locator('#forecast-summary').innerText();
        assert.match(summary, /1 个额度池预计在重置前用完/);
        assert.match(summary, /1 个额度池已用完/);
        assert.match(summary, /最早预计用完.*示例账号一.*5 小时/s);

        for (const { status, text } of scenarios) {
          const window = page.locator('[data-forecast="' + status + '"]').first();
          assert.match(await window.innerText(), text);
          assert.equal(await window.locator('.history-line').count(), 1, status);
          const hasFutureReset = status !== 'reset_passed';
          assert.equal(await window.locator('.current-point').count(), Number(hasFutureReset), status);
          assert.equal(await window.locator('.reset-line').count(), Number(hasFutureReset), status);
          assert.equal(await window.locator('.forecast-line').count(),
            Number(['exhausts_before_reset', 'lasts_to_reset'].includes(status)), status);
          assert.equal(await window.locator('.exhaustion-point').count(), Number(status === 'exhausts_before_reset'), status);
        }
        const atRisk = page.locator('[data-forecast="exhausts_before_reset"]').first();
        const exhaustionX = Number(await atRisk.locator('.exhaustion-point').getAttribute('cx'));
        const startX = Number(await atRisk.locator('.current-point').getAttribute('cx'));
        const resetX = Number(await atRisk.locator('.reset-line').getAttribute('x1'));
        assert.equal((exhaustionX - startX) / (resetX - startX), 1.5 / 5);
        const lasts = page.locator('[data-forecast="lasts_to_reset"]');
        const project = lasts.locator('.forecast-line');
        const rise = Number(await project.getAttribute('y1')) - Number(await project.getAttribute('y2'));
        assert.ok(Math.abs(rise - 70 * (4 * 4 / 100)) < 0.01);
        const unknownReset = page.locator('[data-forecast="exhausts"]');
        assert.match(await unknownReset.innerText(), /未提供/);
        assert.equal(await unknownReset.locator('.exhaustion-point').count(), 1);
        assert.equal(await unknownReset.locator('.history-point').count(), 1);
        assert.equal(await page.locator('[style]').count(), 0);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
        assert.equal(await page.evaluate(() => [...document.querySelectorAll('.timeline')].every(svg =>
          svg.clientWidth > 230 && svg.clientHeight > 60)), true);
        assert.deepEqual(await page.evaluate(() => window.cspViolations), []);
        assert.deepEqual(errors, []);
        if (evidence) await page.screenshot({ path: resolve(evidence, width + '-' + colorScheme + '.png'), fullPage: true });
        await page.close();
        console.log(width + 'px ' + colorScheme + ' PASS: all forecast states, summary, charts, no overflow, JS errors or CSP violations');
      }
    } finally {
      await browser.close();
    }
  } finally {
    output.close();
    server.kill();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
