"""Explicit manual browser acceptance for standalone demo; never joins unittest discovery."""
import json
from pathlib import Path
import platform
import subprocess
import sys
import threading
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from opena2a.server import create_server, load_demo_snapshot

EVIDENCE = ROOT / '.worktree/open-source-preview-20261005'
SCRIPT = r'''async (page) => {
  const results = [];
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
  const check = (name, ok) => { if (!ok) throw Error(name); results.push(name); };
  const ids = async () => {
    const graph = await page.locator('.graph-node').evaluateAll(ns => ns.map(n => n.dataset.agentId).sort());
    const list = await page.locator('details.agent').evaluateAll(ns => ns.map(n => n.dataset.agentKey).sort());
    if (JSON.stringify(graph) !== JSON.stringify(list)) throw Error('graph/list identities disagree');
    return graph;
  };
  const details = () => page.locator('#graph-details').innerText();
  const refresh = async () => { await page.locator('#refresh-button').click(); await page.waitForFunction(() => !document.querySelector('#refresh-button').disabled); };
  const reset = () => page.locator('#reset-filters').click();
  const selectFirst = () => page.locator('.graph-node').first().evaluate(el => el.dispatchEvent(new MouseEvent('click', {bubbles: true})));
  const selectRelation = () => page.locator('.graph-relation').first().evaluate(el => el.dispatchEvent(new MouseEvent('click', {bubbles: true})));

  try {
    await page.setViewportSize({width: 1440, height: 1000});

    let release;
    const heldResponse = new Promise(resolve => { release = resolve; });
    await page.route('**/api/directory', async route => { await heldResponse; return route.continue(); });
    try {
      await page.goto(url);
      await page.locator('[data-view="graph"]').click();
      release();
      await page.waitForSelector('.graph-node');
      check('graph click before first response receives demo Project default', await page.locator('#graph-mode').inputValue() === 'project');
    } finally {
      release();
      await page.unroute('**/api/directory');
    }
    await page.goto(url);
    await page.waitForSelector('.graph-node');

    const banner = page.locator('#demo-banner');
    check('persistent bilingual banner visible', !(await banner.isHidden()));
    check('banner bilingual content', (await banner.innerText()).includes('合成演示数据') && (await banner.innerText()).includes('Synthetic demo data'));
    check('default graph view', await page.locator('#graph-view').isVisible() && await page.locator('#list-view').isHidden() && await page.locator('[data-view="graph"]').getAttribute('aria-pressed') === 'true');
    check('default project mode', await page.locator('#graph-mode').inputValue() === 'project');

    const agentIds = await ids();
    check('graph and list full IDs agree', agentIds.length === 12);
    check('counts 11 local 1 unknown', await page.locator('#metric-local').innerText() === '11' && await page.locator('#metric-unknown').innerText() === '1');
    check('default zero relations', await page.locator('.graph-relation').count() === 0);

    await selectFirst();
    check('selected first node relation count 1', await page.locator('.graph-relation').count() === 1);
    await selectRelation();
    const relDetails = await details();
    check('relation details full key and origins', relDetails.includes('synthetic-planner') && relDetails.includes('launchpad-01') && relDetails.includes('synthetic:launchpad/atlas-planner') && relDetails.includes('synthetic:launchpad/nova-builder'));
    check('relation explanation note', relDetails.includes('不证明已经执行或发生通信'));

    await page.locator('#project-filter').selectOption('["launchpad"]');
    check('project filter first 4 agents', (await ids()).length === 4);
    await reset();
    check('reset restores all 12 agents', (await ids()).length === 12);

    await page.locator('#graph-mode').selectOption('worktree');
    await page.locator('[data-view="list"]').click();
    await page.waitForTimeout(5500);
    check('list view and worktree mode survive polling', await page.locator('[data-view="list"]').getAttribute('aria-pressed') === 'true' && await page.locator('#graph-mode').inputValue() === 'worktree');

    await page.locator('[data-view="graph"]').click();
    await page.locator('#graph-mode').selectOption('project');
    await selectFirst();
    await page.locator('#graph-zoom-in').click();
    const transform = await page.locator('#graph-svg > g').getAttribute('transform');
    await refresh();
    check('graph selection and zoom survive refresh', transform === await page.locator('#graph-svg > g').getAttribute('transform') && await page.locator('.graph-node[data-selected="true"]').count() === 1);

    await page.locator('#graph-fit').click();
    await page.setViewportSize({width: 390, height: 1000});
    check('mobile 390 no horizontal overflow', await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    check('mobile details below canvas', await page.evaluate(() => document.querySelector('#graph-details').getBoundingClientRect().top >= document.querySelector('#graph-container').getBoundingClientRect().bottom));
    await page.setViewportSize({width: 1440, height: 1000});

    await page.route('**/api/directory', route => { const copy = JSON.parse(JSON.stringify(snapshot)); delete copy.demo; return route.fulfill({json: copy}); });
    await refresh();
    check('fixture real-mode hides demo banner', await page.locator('#demo-banner').isHidden());
    await page.reload();
    await page.waitForFunction(() => !document.querySelector('#refresh-button').disabled && document.querySelector('#metric-local').textContent === '11');
    check('fixture real-mode first view list/worktree', await page.locator('#list-view').isVisible() && await page.locator('#graph-mode').inputValue() === 'worktree');
    await page.unroute('**/api/directory');
    await page.reload();
    await page.waitForSelector('.graph-node');
    check('demo banner restored after fixture unroute', !(await page.locator('#demo-banner').isHidden()));
    check('no page or console errors', errors.length === 0);

    return {status: 'passed', checks: results, environment: {userAgent: await page.evaluate(() => navigator.userAgent), viewport: page.viewportSize(), demo: true, agents: 12}};
  } catch (error) {
    return {status: 'failed', checks: results, error: String(error), environment: {userAgent: await page.evaluate(() => navigator.userAgent), demo: true}};
  }
}'''


def main():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    report = {'status': 'not-executed', 'environment': {'python': platform.python_version(), 'platform': platform.platform(), 'demo': True}, 'checks': []}
    try:
        status_proc = subprocess.run(['remote-browser', 'status'], capture_output=True, text=True, timeout=15)
        raw_status = json.loads(status_proc.stdout) if status_proc.stdout else {}
        if status_proc.returncode != 0 or not raw_status.get('ok'):
            raise RuntimeError(raw_status.get('error') or raw_status.get('detail') or status_proc.stderr or status_proc.stdout or 'remote-browser bridge unavailable')
    except Exception as err:
        report['reason'] = f'remote-browser bridge unavailable: {err}'
        (EVIDENCE / 'demo-browser-results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f"未验收 (exit 2)：{report['reason']}")
        return 2

    session, server, opened = 'opena2a-demo-' + uuid.uuid4().hex[:10], None, False

    def browser(*args, timeout=60):
        res = subprocess.run(['remote-browser', '--session', session, *args], capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            raise RuntimeError(res.stderr or res.stdout)
        return res.stdout

    try:
        snapshot = load_demo_snapshot()
        for port in (29005, 29006, 29007):
            try:
                server = create_server(None, port, snapshot=snapshot)
                break
            except OSError:
                continue
        if server is None:
            raise RuntimeError('未验收：no free forwarded demo port')
        threading.Thread(target=server.serve_forever, daemon=True).start()

        browser('open', 'about:blank')
        opened = True
        url = f'http://127.0.0.1:{server.server_port}/'
        script = SCRIPT.replace('const results = [];', f'const snapshot = {json.dumps(snapshot)};\n  const url = {json.dumps(url)};\n  const results = [];', 1)
        output = browser('run-code', script)
        (EVIDENCE / 'demo-browser-output.txt').write_text(output, encoding='utf-8')

        start = output.find('### Result')
        end = output.find('### Ran Playwright code', start)
        if start == -1 or end == -1:
            raise RuntimeError(f'Unexpected output format:\n{output}')
        payload = output[start + len('### Result'):end].strip()
        browser_report = json.loads(payload)
        report['environment'].update(browser_report.pop('environment', {}))
        report.update(browser_report)

        # Focus firstProject (launchpad) and firstAgent for readable screenshots
        browser('run-code', r'''async(page)=>{
            await page.locator('#project-filter').selectOption('["launchpad"]');
            await page.locator('[data-view="graph"]').click();
            await page.locator('#graph-mode').selectOption('run');
            await page.locator('#graph-mode').selectOption('project');
            await page.locator('#graph-fit').click();
            await page.locator('.graph-node').first().evaluate(el=>el.dispatchEvent(new MouseEvent('click',{bubbles:true})));
            await page.locator('#graph-view').evaluate(el=>el.scrollIntoView());
        }''')
        browser('screenshot', str(EVIDENCE / 'demo-desktop.png'))
        browser('run-code', r'async(page)=>{await page.setViewportSize({width:390,height:1000});await page.locator("#graph-fit").click();await page.locator("#graph-view").evaluate(el=>el.scrollIntoView());}')
        browser('screenshot', str(EVIDENCE / 'demo-mobile.png'))

        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get('status') == 'passed' else 1
    except Exception as error:
        report.update(status='failed', error=str(error))
        print(f"Browser acceptance failed: {error}")
        return 1
    finally:
        (EVIDENCE / 'demo-browser-results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        if opened:
            try:
                subprocess.run(['remote-browser', '--session', session, 'close'], capture_output=True, text=True, timeout=10)
            except Exception:
                pass
        if server:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    raise SystemExit(main())
