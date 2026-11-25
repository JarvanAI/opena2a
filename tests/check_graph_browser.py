"""Explicit Windows Edge fixture acceptance; never joins unittest discovery."""
import functools
import http.server
import json
from pathlib import Path
import platform
import subprocess
import threading
import uuid

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / '.worktree/agent-os-v1.1'
SCRIPT = r'''async (page) => {
const results = [];
const clone = x => JSON.parse(JSON.stringify(x));
let response = clone(fixture), fail = false, requests = 0;
await page.route('**/api/directory', route => { requests++; return fail ? route.abort('failed') : route.fulfill({json:response}); });
await page.setViewportSize({width:1440,height:1000});
await page.goto(url);
await page.locator('[data-view="graph"]').click();
const check = (name, ok) => {if(!ok) throw Error(name); results.push(name);};
const ids = async () => {const graph=await page.locator('.graph-node').evaluateAll(ns=>ns.map(n=>n.dataset.agentId).sort());const list=await page.locator('details.agent').evaluateAll(ns=>ns.map(n=>n.dataset.agentKey).sort());if(JSON.stringify(graph)!==JSON.stringify(list))throw Error('graph/list filtered identities disagree');return graph;};
const identity = a => JSON.stringify(a.key);
const A = identity(fixture.agents[0]), B = identity(fixture.agents[1]);
const expected = fixture.agents.filter(a=>a.host_status!=='remote').map(identity).sort();
const activate = async (selector,id,attribute='agentId') => page.locator(selector).evaluateAll((nodes,{id,attribute})=>{const n=nodes.find(n=>n.dataset[attribute]===id); if(!n)throw Error('missing '+id);n.dispatchEvent(new MouseEvent('click',{bubbles:true}));},{id,attribute});
const focus = () => activate('.graph-node',A);
const refresh = async () => {const before=requests; await page.evaluate(()=>document.querySelector('#refresh-button').click()); await page.waitForFunction(()=>!document.querySelector('#refresh-button').disabled);check('refresh fetched API',requests>before);};
const reset = () => page.locator('#reset-filters').click();
const equal = (a,b)=>JSON.stringify(a)===JSON.stringify(b);
const text = () => page.locator('body').innerText();
const details = () => page.locator('#graph-details').innerText();
const mode = value=>page.locator('#graph-mode').selectOption(value);
try {
check('TC01 graph five complete identities',equal(await ids(),expected));
check('TC01 list same final identities',equal(await page.locator('details.agent').evaluateAll(ns=>ns.map(n=>n.dataset.agentKey).sort()),expected));
check('TC01 default zero relations',await page.locator('.graph-relation').count()===0);
await focus();
check('TC01 focused one relation',await page.locator('.graph-relation').count()===1);
await page.locator('.graph-relation').first().focus();await page.keyboard.press('Enter');
let d=await details();check('TC06 explicit relation warning and absent event time',d.includes('不证明已经执行或发生通信')&&d.includes('未提供'));
check('TC02 full task and both origins',d.includes('["planner",null,"R1","T1"]')&&d.includes('fixture:F6/a/1')&&d.includes('fixture:F6/b/1'));
await page.locator('#clear-graph-focus').click();check('TC08 clear button clears relation details',!(await details()).includes('来源端原引用'));
await activate('.graph-group',await page.locator('.graph-group').first().getAttribute('data-group-id'),'groupId');
await page.locator('#clear-graph-focus').click();check('TC08 clear button clears group details',!(await details()).includes('完整分组身份'));
response=clone(fixture);
for(const index of [0,1]){const m=clone(response.agents[index].memberships[0]);response.agents[index].memberships.push(clone(m));m.task.key[3]='T2';m.origin_ref+='-T2';response.agents[index].memberships.push(m);}
await refresh();await focus();check('TC02 duplicates merge multiple tasks',await page.locator('.graph-relation').count()===1&&(await page.locator('.graph-relation').textContent()).includes('2 个'));
response=clone(fixture);await refresh();
await page.locator('#project-filter').selectOption('["P1"]');check('TC03 P1 three identities',(await ids()).length===3);
await page.locator('#run-filter').selectOption('["planner",null,"R1"]');check('TC03 R1 two identities',(await ids()).length===2);
await page.locator('#run-filter').selectOption('["planner",null,"R2"]');check('TC03 R2 only c',(await ids()).length===1&&await page.locator('.graph-relation').count()===0);
await page.locator('#project-filter').selectOption('["P2"]');check('TC03 P2 only a',equal(await ids(),[A]));
// Existing Run selection can be unavailable after Project changes; inject only a control option, never product state.
await page.locator('#run-filter').evaluate(el=>{const o=document.createElement('option');o.value='["planner",null,"R1"]';el.append(o);});
await page.locator('#run-filter').selectOption('["planner",null,"R1"]');check('TC03 P2 plus R1 cannot join memberships',(await ids()).length===0);
await reset();await page.locator('#worktree-filter').selectOption('/fixture/shared');check('TC03 registered directory matches a c',(await ids()).length===2);await reset();
for(const [query,count] of [['worker',2],['fixturebrand',5],['IMPLEMENTER',1],['auth-2',1],['[.*',0]]){await page.locator('#agent-search').fill(query);check('TC05 literal search '+query,(await ids()).length===count);}
await reset();check('TC05 totals unchanged',await page.locator('#metric-local').innerText()==='4'&&await page.locator('#metric-unknown').innerText()==='1');
check('TC04 separate scopes same path',await page.locator('.graph-group').evaluateAll(gs=>gs.filter(g=>g.dataset.groupId.includes('/fixture/shared')).length)===2);
await mode('project');await focus();
const p2='["local","project","P2"]';
await page.locator('[data-action="pin"]').selectOption(p2);
check('TC04 pin selected P2',await page.locator('[data-action="pin"]').inputValue()===p2);
await mode('run');await focus();check('TC04 Run excludes spurious unassociated qualification',await page.locator('[data-action="pin"] option').count()===1);await mode('project');await focus();check('TC04 mode isolated pin restored',await page.locator('[data-action="pin"]').inputValue()===p2);
await activate('[data-action="group-filter"]','["local","project","P1"]','groupId');check('TC04 member filter three identities',(await ids()).length===3);await page.locator('#clear-group-filter').click();await focus();check('TC04 clear restores pin',await page.locator('[data-action="pin"]').inputValue()===p2);
await activate('[data-action="group-filter"]','["local","project","P1"]','groupId');await mode('run');
check('TC04 mode change clears member chip',await page.locator('#group-filter-chip').isHidden());await mode('project');await focus();
const positions=await page.locator('.graph-node,.graph-group').evaluateAll(ns=>ns.map(n=>[n.dataset.agentId||n.dataset.groupId,n.getAttribute('transform')]));
await page.locator('#graph-zoom-in').click();await page.locator('[data-pan="40,0"]').click();
const transform=await page.locator('#graph-svg > g').getAttribute('transform');
await page.locator('.graph-node').evaluateAll((ns,id)=>ns.find(n=>n.dataset.agentId===id).focus(),A);
await refresh();check('TC07 unchanged layout',equal(positions,await page.locator('.graph-node,.graph-group').evaluateAll(ns=>ns.map(n=>[n.dataset.agentId||n.dataset.groupId,n.getAttribute('transform')]))));
check('TC07 transform selection and keyboard focus survive refresh',transform===await page.locator('#graph-svg > g').getAttribute('transform')&&await page.evaluate(id=>document.activeElement.dataset.agentId===id,A));
await page.keyboard.press('Escape');check('TC08 Escape clears focus',await page.locator('.graph-node[data-selected="true"]').count()===0);
await page.locator('.graph-node').evaluateAll((ns,id)=>ns.find(n=>n.dataset.agentId===id).focus(),A);await page.keyboard.press(' ');check('TC08 visible SVG keyboard focus',await page.evaluate(()=>getComputedStyle(document.activeElement).outlineStyle!=='none'));check('TC08 space activates SVG node',await page.locator('.graph-node[data-selected="true"]').count()===1);
await activate('[data-action="collapse"]',p2,'groupId');check('TC07 collapse clears selection',await page.locator('.graph-node[data-selected="true"]').count()===0);await page.waitForTimeout(5500);check('TC07 automatic refresh keeps group closed',await page.locator('.graph-node').evaluateAll((ns,id)=>ns.find(n=>n.dataset.agentId===id).getAttribute('display')==='none',A));
await activate('[data-action="collapse"]',p2,'groupId');await focus();response.agents[0].memberships=response.agents[0].memberships.slice(0,1);await refresh();check('TC07 invalid pin warns',(await text()).includes('归属已变化'));
response.agents=response.agents.filter(a=>identity(a)!==A);await refresh();check('TC07 removed agent clears focus',await page.locator('.graph-node[data-selected="true"]').count()===0);
response=clone(fixture);await reset();await refresh();await mode('project');await focus();
const priorGroups=await page.locator('.graph-group').evaluateAll(ns=>ns.map(n=>[n.dataset.groupId,n.getAttribute('transform')]));
const added=clone(fixture.agents[3]);added.key=['zz-fixture','prof','new'];added.name='new';added.memberships=[{project:{id:'ZZ',name:'ZZ'},run:null,task:null,origin_ref:'fixture:new'}];response.agents.push(added);await refresh();
const currentGroups=await page.locator('.graph-group').evaluateAll(ns=>ns.map(n=>[n.dataset.groupId,n.getAttribute('transform')]));
check('TC07 existing group positions stable after addition',priorGroups.filter(([id])=>id==='["local","project","P1"]'||id==='["local","project","P2"]').every(([id,pos])=>currentGroups.some(([nowId,nowPos])=>nowId===id&&nowPos===pos)));
response=clone(fixture);await refresh();await focus();
for(const status of ['error','not-configured']){response.classification.status=status;await refresh();check('TC06 '+status+' clears old lines and groups',await page.locator('.graph-relation').count()===0&&!(await page.locator('.graph-group').evaluateAll(gs=>gs.map(g=>g.dataset.groupId))).includes('["local","project","P1"]'));}
response=clone(fixture);response.sources[0].status='stale';await refresh();check('TC06 source stale preserves identities',equal(await ids(),expected)&&(await text()).includes('上次成功'));
fail=true;await refresh();check('TC06 global failure preserves snapshot',equal(await ids(),expected)&&(await page.locator('#connection').innerText()).includes('陈旧'));fail=false;
response=clone(fixture);response.agents=[];response.counts={local_registered:0,host_unknown:0,remote_excluded:0};await reset();await refresh();check('TC06 legal empty differs from failure',(await text()).includes('合法空名册')&&await page.locator('#connection').innerText()==='');
fail=true;await page.reload();await page.waitForFunction(()=>document.querySelector('#connection').textContent.includes('尚无'));check('TC06 first failure has no snapshot',(await page.locator('#connection').innerText()).includes('尚无'));fail=false;response=clone(fixture);await refresh();await page.locator('[data-view="graph"]').click();
const malicious='<img src="/fixture-injection-request" onerror="window.__fixtureInjected=1">';
let injectionRequests=0;page.on('request',r=>{if(r.url().includes('fixture-injection-request'))injectionRequests++;});
for(const field of ['name','brand','role','description','worktree_path'])response.agents[0][field]=malicious;
response.agents[0].memberships[0].origin_ref=malicious;await refresh();await focus();check('TC08 fields are inert text',!(await page.evaluate(()=>window.__fixtureInjected))&&injectionRequests===0&&(await details()).includes(malicious));
await page.locator('#graph-fit').click();await page.setViewportSize({width:390,height:1000});
check('TC08 narrow page no horizontal overflow',await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
check('TC08 narrow details below canvas',await page.evaluate(()=>document.querySelector('#graph-details').getBoundingClientRect().top>=document.querySelector('#graph-container').getBoundingClientRect().bottom));
await page.setViewportSize({width:1440,height:1000});
response=clone(fixture);response.agents=Array.from({length:100},(_,i)=>{const a=clone(fixture.agents[0]);a.key=['fixture-100','profile','agent-'+i];a.name='agent-'+i;a.worktree_path='/fixture/100';a.memberships=[clone(fixture.agents[0].memberships[0])];return a;});response.counts={local_registered:100,host_unknown:0,remote_excluded:0};await reset();await refresh();await mode('worktree');
check('TC09 hundred identities default zero lines',(await ids()).length===100&&await page.locator('.graph-relation').count()===0);
await page.locator('#agent-search').fill('agent-99');check('TC09 search',(await ids()).length===1);await reset();await page.locator('#project-filter').selectOption('["P1"]');await page.locator('#worktree-filter').selectOption('/fixture/100');check('TC09 combined filter',(await ids()).length===100);
const group=await page.locator('.graph-group').first().getAttribute('data-group-id');await activate('[data-action="collapse"]',group,'groupId');check('TC09 collapse hides all 100 graph nodes',await page.locator('.graph-node').evaluateAll(ns=>ns.length===100&&ns.every(n=>n.getAttribute('display')==='none')));await activate('[data-action="collapse"]',group,'groupId');check('TC09 expand shows all 100 graph nodes',await page.locator('.graph-node').evaluateAll(ns=>ns.length===100&&ns.every(n=>n.getAttribute('display')!=='none')));await page.locator('.graph-node').first().focus();await page.keyboard.press('Enter');check('TC09 focused one-hop lines',await page.locator('.graph-relation').count()===99);await refresh();check('TC09 refresh preserves 100 graph/list identities',(await ids()).length===100);
return {status:'passed',checks:results,environment:{userAgent:await page.evaluate(()=>navigator.userAgent),viewport:page.viewportSize(),fixture:true,agents:100}};
} catch(error) {return {status:'failed',checks:results,error:String(error),environment:{userAgent:await page.evaluate(()=>navigator.userAgent),fixture:true}};}
}'''


def main():
    session = 'opena2a-graph-' + uuid.uuid4().hex[:10]
    server = None
    opened = False
    report = {'status': 'not-executed', 'environment': {'python': platform.python_version(), 'session': session, 'fixture': True}, 'checks': []}
    EVIDENCE.mkdir(parents=True, exist_ok=True)

    def browser(*args):
        result = subprocess.run(['remote-browser', '--session', session, *args], capture_output=True, text=True, timeout=180)
        if result.returncode:
            raise RuntimeError(result.stderr or result.stdout)
        return result.stdout

    try:
        status = subprocess.run(['remote-browser', 'status'], capture_output=True, text=True, timeout=120)
        if status.returncode or not json.loads(status.stdout).get('ok'):
            raise RuntimeError('未验收：Windows browser bridge unavailable: ' + status.stdout + status.stderr)
        fixture = json.loads((ROOT / 'tests/fixtures/graph_snapshot.json').read_text(encoding='utf-8'))
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT / 'opena2a/web'))
        for port in (29005, 29006, 29007):
            try:
                server = http.server.ThreadingHTTPServer(('127.0.0.1', port), handler)
                break
            except OSError:
                continue
        if server is None:
            raise RuntimeError('未验收：no free forwarded fixture port')
        threading.Thread(target=server.serve_forever, daemon=True).start()
        browser('open', 'about:blank')
        opened = True
        script = SCRIPT.replace('const results = [];', 'const fixture = ' + json.dumps(fixture) + ';\nconst url = ' + json.dumps(f'http://127.0.0.1:{server.server_port}/') + ';\nconst results = [];', 1)
        output = browser('run-code', script)
        (EVIDENCE / 'browser-output.txt').write_text(output, encoding='utf-8')
        # Playwright CLI prints its returned JSON between result and code sections.
        start = output.find('### Result')
        end = output.find('### Ran Playwright code', start)
        payload = output[start + len('### Result'):end].strip()
        browser_report = json.loads(payload)
        report['environment'].update(browser_report.pop('environment', {}))
        report.update(browser_report)
        browser('run-code', 'async(page)=>{await page.locator("#graph-view").evaluate(el=>el.scrollIntoView());}')
        browser('screenshot', str(EVIDENCE / 'graph-100-desktop.png'))
        browser('run-code', 'async(page)=>{await page.setViewportSize({width:390,height:1000});await page.locator("#graph-view").evaluate(el=>el.scrollIntoView());}')
        browser('screenshot', str(EVIDENCE / 'graph-100-mobile.png'))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report['status'] == 'passed' else 1
    except Exception as error:
        report.update(status='failed', error=str(error))
        print(str(error))
        return 1
    finally:
        (EVIDENCE / 'browser-results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        if opened:
            try:
                subprocess.run(['remote-browser', '--session', session, 'close'], capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:
                print('限制：关闭自己的 fixture tab 超时；fixture 服务仍会关闭。')
        if server:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    raise SystemExit(main())
