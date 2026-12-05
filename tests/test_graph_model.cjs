const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const fixture = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/graph_snapshot.json')));
const context = vm.createContext({});
const modelPath = path.join(__dirname, '../opena2a/web/graph-model.js');
if (fs.existsSync(modelPath)) vm.runInContext(fs.readFileSync(modelPath, 'utf8'), context);
const build = (s=fixture,f={},o={}) => {
  assert.equal(typeof context.buildGraphModel, 'function', 'pure graph model must exist');
  return JSON.parse(JSON.stringify(context.buildGraphModel(s,f,o)));
};
const copy = () => structuredClone(fixture);
const id = i => JSON.stringify(fixture.agents[i].key);
const project = p => JSON.stringify([p]);
const run = r => JSON.stringify(['planner',null,r]);
const group = p => JSON.stringify(['local','project',p]);
test('TC01 complete identities, remote exclusion and focused one-hop tasks', () => {
 const m=build(); assert.equal(m.nodes.length,5); assert.equal(m.relations.length,0);
 assert.deepEqual(m.nodes.map(n=>n.id).sort(),m.agents.map(a=>JSON.stringify(a.key)).sort());
 const f=build(fixture,{}, {focusedAgentId:id(0),showTaskLinks:true});
 assert.equal(f.relations.length,1); assert.equal(f.relations[0].id,JSON.stringify([id(0),id(1)].sort()));
 assert.deepEqual(f.relations[0].tasks[0].key,['planner',null,'R1','T1']);
 assert.equal(f.relations[0].eventTime,null); assert.match(f.relations[0].explanation,/不证明/);
});
test('TC02 duplicate memberships and multiple tasks preserve both origins',()=>{
 const s=copy(); for(const i of [0,1]) {
  s.agents[i].memberships.push(structuredClone(s.agents[i].memberships[0]));
  const m=structuredClone(s.agents[i].memberships[0]);m.task.key[3]='T2';m.task.title='Task Two';m.origin_ref+=':T2';s.agents[i].memberships.push(m);
 }
 const m=build(s,{}, {focusedAgentId:id(0),showTaskLinks:true});assert.equal(m.nodes.length,5);assert.equal(m.relations.length,1);
 assert.equal(m.relations[0].tasks.length,2);assert.match(m.relations[0].label,/2/);
 assert.deepEqual(m.relations[0].tasks[0].sourceOrigins,['fixture:F6/b/1']);
 assert.deepEqual(m.relations[0].tasks[0].targetOrigins,['fixture:F6/a/1']);
 s.agents[1].memberships=s.agents[1].memberships.filter(m=>m.task.key[3]!=='T2');assert.equal(build(s,{}, {focusedAgentId:id(0),showTaskLinks:true}).relations[0].tasks.length,1);
});
test('TC03 same-membership filters and registered directory',()=>{
 for(const [f,count] of [[{project:project('P1')},3],[{run:run('R1')},2],[{run:run('R2')},1],[{project:project('P2')},1],[{project:project('P2'),run:run('R1')},0],[{worktree:'/fixture/shared'},2],[{worktree:'/fixture/execution/a'},0]]) assert.equal(build(fixture,f).nodes.length,count);
 const m=build(fixture,{run:run('R2')},{focusedAgentId:id(0),showTaskLinks:true});assert.equal(m.focusedAgentId,null);assert.equal(m.relations.length,0);assert.equal(m.notifications[0].type,'focus-invalid');
});
test('TC04 scope groups, unknown priority, no spurious unassociated run',()=>{
 const m=build();assert.notEqual(m.nodes.find(n=>n.id===id(0)).anchorGroupId,m.nodes.find(n=>n.id===id(2)).anchorGroupId);
 assert.equal(m.nodes.find(n=>n.id===id(3)).anchorGroupId,JSON.stringify(['local','worktree',null]));
 assert.equal(m.nodes.find(n=>n.id===id(4)).anchorGroupId,JSON.stringify(['unknown','worktree']));
 const p=build(fixture,{}, {mode:'project'});assert.equal(p.groups.find(g=>g.id===group('P1')).memberIds.length,3);assert.equal(p.nodes.find(n=>n.id===id(0)).groupIds.length,2);
 const r=build(fixture,{}, {mode:'run'});assert.equal(r.nodes.find(n=>n.id===id(0)).groupIds.length,1);assert.match(r.groups.find(g=>g.id===JSON.stringify(['local','run','planner',null,'R1'])).label,/P1.*planner/);
 assert.equal(build(fixture,{project:project('P2')},{mode:'run'}).nodes[0].anchorGroupId,JSON.stringify(['local','run',null]));
});
test('TC04 pins isolate modes and group filter forces anchor then restores',()=>{
 const pinnedGroups={project:{[id(0)]:group('P2')}};
 assert.equal(build(fixture,{}, {mode:'project',pinnedGroups}).nodes.find(n=>n.id===id(0)).anchorGroupId,group('P2'));
 const filtered=build(fixture,{}, {mode:'project',pinnedGroups,groupId:group('P1')});assert.equal(filtered.nodes.length,3);assert.equal(filtered.nodes.find(n=>n.id===id(0)).anchorGroupId,group('P1'));
 assert.notEqual(build(fixture,{}, {mode:'run',pinnedGroups}).nodes.find(n=>n.id===id(0)).anchorGroupId,group('P2'));
 const invalid=build(fixture,{project:project('P1')},{mode:'project',pinnedGroups});assert.equal(invalid.notifications[0].type,'pin-invalid');
});
test('TC05 literal search fields share final list identities and preserve totals',()=>{
 for(const [search,n] of [['WORKER',2],['fixturebrand',5],['auth-2',1],['prof-2',1],['[.*',0]]) {const m=build(fixture,{}, {search});assert.equal(m.nodes.length,n);assert.equal(m.agents.length,n);assert.equal(m.counts.local_registered,4);assert.equal(m.counts.matched_total,n);}
 assert.equal(build(fixture,{project:project('P1')},{search:'worker'}).nodes.length,2);
});
test('collected model, project and branch match literal search without creating memberships', () => {
  const snapshot = copy();
  Object.assign(snapshot.agents[3], {model: 'test-model', project: 'Sample [Project]', branch: 'feat/new'});
  for (const search of ['TEST-MODEL', '[project]', 'FEAT/NEW']) {
    for (const mode of ['project', 'run']) {
      const model = build(snapshot, {}, {mode, search, focusedAgentId: id(3), showTaskLinks: true});
      assert.deepEqual(model.nodes.map(node => node.id), [id(3)]);
      assert.deepEqual(model.nodes[0].groupIds, [JSON.stringify(['local', mode, null])]);
      assert.deepEqual(model.nodes[0].memberships, []);
      assert.deepEqual(model.relations, []);
    }
  }
});

test('Orca project and Registry filters use exact values and combine with memberships', () => {
  const snapshot = copy();
  Object.assign(snapshot.agents[0], {project: 'Orca Project', brand: 'Fixture A', role: 'lead', binding_state: 'live'});
  Object.assign(snapshot.agents[1], {project: 'Orca Project Extra', brand: 'Fixture A Plus', role: 'lead-helper', binding_state: 'stale'});
  Object.assign(snapshot.agents[3], {project: 'Orca Project', binding_state: 'stale'});
  const filters = {orca_project: 'Orca Project', brand: 'Fixture A', role: 'lead', binding_state: 'live'};
  for (const [field, value] of Object.entries(filters)) {
    const expected = field === 'orca_project' ? [id(0), id(3)] : [id(0)];
    assert.deepEqual(build(snapshot, {[field]: value}).nodes.map(node => node.id).sort(), expected.sort(), field);
    assert.equal(build(snapshot, {[field]: value.toUpperCase()}).nodes.length, 0, field);
  }
  assert.deepEqual(build(snapshot, {...filters, project: project('P1'), run: run('R1')}).nodes.map(node => node.id), [id(0)]);
  assert.equal(build(snapshot, {...filters, project: project('P2'), run: run('R1')}).nodes.length, 0);
  assert.deepEqual(build(snapshot, {orca_project: 'Orca Project'}, {mode: 'project'}).nodes.find(node => node.id === id(3)).memberships, []);
});

test('literal search includes Workspace, Effort, binding state, registered path, and description', () => {
  const snapshot = copy();
  Object.assign(snapshot.agents[3], {
    workspace: 'Workspace [test]', effort: 'xhigh', binding_state: 'stale',
    worktree_path: '/fixture/unique-tree', description: 'Assigned reviewer',
  });
  for (const search of ['WORKSPACE [TEST]', 'XHIGH', 'STALE', '/FIXTURE/UNIQUE-TREE', 'ASSIGNED REVIEWER']) {
    assert.deepEqual(build(snapshot, {}, {search}).nodes.map(node => node.id), [id(3)], search);
  }
});

test('list and selected graph node render metadata as text and handle missing values', async () => {
  class Element {
    constructor(tag) {
      this.tag = tag;
      this.children = [];
      this.dataset = {};
      this.style = {};
      this.listeners = {};
      this.text = '';
    }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    addEventListener(event, callback) { this.listeners[event] = callback; }
    change(value, event = 'change') { this.value = value; this.listeners[event]({target: this}); }
    setAttribute() {}
    contains() { return false; }
    set innerHTML(_) { throw new Error('HTML injection'); }
    set textContent(text) { this.text = text; }
    get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
  }

  const snapshot = copy();
  Object.assign(snapshot.agents[0], {
    model: 'test-model', effort: 'high', project: '<img src=x>', workspace: 'Fixture workspace',
    branch: 'feature/branch', binding_state: 'live',
    session_id: '00000000-0000-4000-8000-0000000000a1',
    orca_session_id: '00000000-0000-4000-9000-0000000000b1',
  });
  Object.assign(snapshot.agents[3], {
    model: null, effort: null, project: 'Collected project', branch: null, binding_state: null,
    session_id: null, orca_session_id: null,
  });
  const remote = snapshot.agents.find(agent => agent.host_status === 'remote');
  Object.assign(remote, {project: 'Remote fixture', brand: 'remote-brand', role: 'remote-role', binding_state: 'unknown'});
  const elements = new Map();
  let ready;
  const document = {
    addEventListener: (_, callback) => { ready = callback; },
    getElementById: key => {
      if (!elements.has(key)) elements.set(key, new Element('div'));
      return elements.get(key);
    },
    querySelectorAll: () => [],
    createElement: tag => new Element(tag),
    createElementNS: (_, tag) => new Element(tag),
    createTextNode: text => ({textContent: text}),
  };
  const browser = vm.createContext({
    document, setInterval() {}, fetch: async () => ({ok: true, json: async () => snapshot}),
  });
  for (const script of ['graph-model.js', 'graph-view.js', 'app.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../opena2a/web', script), 'utf8'), browser);
  }
  ready();
  await new Promise(resolve => setImmediate(resolve));

  const list = elements.get('local-list');
  const summary = key => list.children.find(row => row.dataset.agentKey === key).children[0];
  assert.match(summary(id(0)).textContent, /FixtureBrand · test-model \(high\)/);
  assert.match(summary(id(0)).textContent, /P1.*feature\/branch/);
  assert.doesNotMatch(summary(id(0)).textContent, /<img/);
  assert.match(summary(id(0)).textContent, /Workspace · Fixture workspace/);
  assert.match(summary(id(0)).textContent, /绑定状态.*live/);
  assert.match(summary(id(3)).textContent, /Collected project/);
  assert.equal(summary(id(3)).children[1].children[1].textContent, snapshot.agents[3].brand);
  assert.match(list.textContent, /Session ID00000000-0000-4000-8000-0000000000a1/);
  assert.match(list.textContent, /Orca Session ID00000000-0000-4000-9000-0000000000b1/);
  assert.match(list.textContent, /Orca 项目<img src=x>WorkspaceFixture workspace/);
  assert.doesNotMatch(list.textContent, /AO 来源任务/);

  const details = new Element('aside');
  const graph = browser.createGraphView(new Element('div'), details, () => {});
  graph.update(build(snapshot, {}, {focusedAgentId: id(0)}));
  for (const text of ['模型：test-model', 'Effort：high',
                      'Session ID：00000000-0000-4000-8000-0000000000a1',
                      'Orca Session ID：00000000-0000-4000-9000-0000000000b1',
                      'Orca 项目：<img src=x>', '分支：feature/branch', '绑定状态：live']) {
    assert.ok(details.textContent.includes(text), text);
  }
  graph.update(build(snapshot, {}, {focusedAgentId: id(3)}));
  assert.match(details.textContent, /模型：未提供/);
  assert.match(details.textContent, /Session ID：未提供/);
  assert.match(details.textContent, /Orca Session ID：未提供/);
  assert.match(details.textContent, /Orca 项目：Collected project/);

  const selections = {
    'orca-project-filter': snapshot.agents[0].project,
    'brand-filter': snapshot.agents[0].brand,
    'role-filter': snapshot.agents[0].role,
    'state-filter': snapshot.agents[0].binding_state,
    'project-filter': project('P1'),
    'run-filter': run('R1'),
    'worktree-filter': snapshot.agents[0].worktree_path,
  };
  for (const [key, value] of Object.entries(selections)) {
    const select = elements.get(key);
    const values = select.children.map(option => option.value);
    assert.ok(values.includes(value), key);
    assert.equal(new Set(values).size, values.length, key);
    assert.equal(values.filter(option => option === '').length, 1, key);
    assert.ok(values.slice(1).every(Boolean), key);
    assert.ok(!values.includes({
      'orca-project-filter': remote.project, 'brand-filter': remote.brand,
      'role-filter': remote.role, 'state-filter': remote.binding_state,
    }[key]), key);
    select.change(value);
  }
  elements.get('agent-search').change('0000000000a1', 'input');
  assert.deepEqual(list.children.map(row => row.dataset.agentKey), [id(0)]);
  elements.get('agent-search').change('0000000000b1', 'input');
  assert.deepEqual(list.children.map(row => row.dataset.agentKey), [id(0)]);
  elements.get('agent-search').change('WORKSPACE', 'input');
  assert.deepEqual(list.children.map(row => row.dataset.agentKey), [id(0)]);
  elements.get('reset-filters').listeners.click();
  for (const key of [...Object.keys(selections), 'agent-search']) assert.equal(elements.get(key).value, '', key);
  assert.equal(list.children.length, 4);
});
test('TC06 non-ok classification discards memberships without changing input',()=>{
 for(const status of ['error','not-configured']) {const s=copy();s.classification.status=status;const before=JSON.stringify(s);const m=build(s,{}, {mode:'project',focusedAgentId:id(0),showTaskLinks:true});assert.equal(m.nodes.length,5);assert.equal(m.relations.length,0);assert.ok(m.nodes.every(n=>n.memberships.length===0&&n.agent.memberships.length===0));assert.ok(m.messages.some(t=>t.includes(status==='error'?'分类错误':'未配置')));assert.equal(JSON.stringify(s),before);}
 const s=copy();s.sources[0].status='stale';assert.equal(build(s).nodes[0].agent.observed_at,fixture.agents.find(a=>JSON.stringify(a.key)===build(s).nodes[0].id).observed_at);
});
test('TC01 tuple encoding distinguishes null, strings and delimiters',()=>{
 const s=copy();s.agents=[null,'null','a|b','a/b'].map((v,i)=>({...s.agents[0],key:['auth',v,'worker'],memberships:[{...s.agents[0].memberships[0],run:{key:['planner',v,'R|1'],title:'Run'},task:{key:['planner',v,'R|1','T|1'],title:'Task'}}]}));
 const m=build(s,{}, {mode:'run',focusedAgentId:JSON.stringify(s.agents[0].key),showTaskLinks:true});assert.equal(m.nodes.length,4);assert.equal(m.groups.length,4);assert.equal(m.relations.length,0);
});
test('TC09 hundred nodes default has no pair expansion and frozen input remains intact',()=>{
 const s=copy();s.agents=Array.from({length:100},(_,i)=>({...s.agents[0],key:['auth','prof','agent-'+i],name:'agent-'+i}));
 const before=JSON.stringify(s);const freeze=o=>{Object.freeze(o);for(const v of Object.values(o))if(v&&typeof v==='object')freeze(v)};freeze(s);
 assert.equal(build(s).relations.length,0);assert.equal(build(s).nodes.length,100);assert.equal(build(s,{}, {focusedAgentId:JSON.stringify(s.agents[0].key),showTaskLinks:true}).relations.length,99);assert.equal(build(s,{}, {search:'agent-99'}).nodes.length,1);assert.equal(JSON.stringify(s),before);
});
test('TC02 null Tasks and shared non-Task properties cannot create a relation',()=>{
 const s=copy();for(const a of s.agents)for(const m of a.memberships)m.task=null;
 assert.equal(build(s,{}, {focusedAgentId:id(0),showTaskLinks:true}).relations.length,0);
 s.agents[0].memberships[0].task=fixture.agents[0].memberships[0].task;
 assert.equal(build(s,{}, {focusedAgentId:id(0),showTaskLinks:true}).relations.length,0);
});
test('TC04 unknown host retains memberships in detail but has only unknown group',()=>{
 const s=copy();s.agents[4].memberships=structuredClone(s.agents[0].memberships);
 const n=build(s,{}, {mode:'project'}).nodes.find(n=>n.id===id(4));assert.equal(n.memberships.length,2);assert.deepEqual(n.groupIds,[JSON.stringify(['unknown','project'])]);
});
test('TC05 role search, literal HTML text and combined group search',()=>{
 assert.equal(build(fixture,{}, {search:'IMPLEMENTER'}).nodes.length,1);
 const s=copy();s.agents[0].name='<img src=x onerror=boom>';
 assert.equal(build(s,{}, {search:'<img'}).nodes.length,1);
 const m=build(fixture,{worktree:'/fixture/shared'},{mode:'project',groupId:group('P1'),search:'worker'});assert.equal(m.nodes.length,2);assert.equal(m.counts.matched_local,2);assert.equal(m.counts.matched_unknown,0);
});
test('TC06 empty, failed and filtered snapshots give distinct explanations',()=>{
 const s=copy();s.agents=[];
 assert.ok(build(s).messages.some(t=>t.includes('合法空名册')));
 s.sources.forEach(source=>source.status='error');assert.ok(build(s).messages.some(t=>t.includes('首次读取失败')));
 assert.ok(build(fixture,{}, {search:'absent'}).messages.some(t=>t.includes('筛选无匹配')));
});
test('TC07 projection is stable under input ordering and pin clearing restores choice',()=>{
 const s=copy();s.agents.reverse();s.agents.forEach(a=>a.memberships.reverse());
 const first=build(fixture,{}, {mode:'project'}),second=build(s,{}, {mode:'project'});
 assert.deepEqual(second.nodes.map(n=>[n.id,n.groupIds,n.anchorGroupId]),first.nodes.map(n=>[n.id,n.groupIds,n.anchorGroupId]));assert.deepEqual(second.groups,first.groups);
 const pins={project:{[id(0)]:group('P2')}};build(fixture,{}, {mode:'project',pinnedGroups:pins,groupId:group('P1')});
 assert.equal(build(fixture,{}, {mode:'project',pinnedGroups:pins}).nodes.find(n=>n.id===id(0)).anchorGroupId,group('P2'));
});
test('source status and last-success metadata remain available by full scope',()=>{
 const s=copy();s.sources[0].status='stale';s.sources[0].last_success_at='2026-10-01T00:00:00Z';
 const before=JSON.stringify(s);const m=build(s);
 assert.deepEqual(m.sources,s.sources);
 assert.equal(m.sources.find(source=>source.authority_id==='auth-1'&&source.profile_id==='prof-1').status,'stale');
 assert.equal(m.sources[0].last_success_at,'2026-10-01T00:00:00Z');assert.equal(JSON.stringify(s),before);
 delete s.sources;assert.deepEqual(build(s).sources,[]);
});
test('demo first presentation is project graph and a later selection is kept', () => {
  assert.equal(typeof context.directoryViewState, 'function');
  const viewState = (...args) => JSON.parse(JSON.stringify(context.directoryViewState(...args)));
  const demo = {demo: true, schema_version: 1};
  assert.deepEqual(viewState(demo, null), {view: 'graph', mode: 'project'});
  assert.deepEqual(viewState(demo, undefined), {view: 'graph', mode: 'project'});
  assert.deepEqual(viewState({schema_version: 1}, null), {view: 'list', mode: 'worktree'});
  assert.deepEqual(viewState({demo: false}, null), {view: 'list', mode: 'worktree'});
  assert.deepEqual(viewState(demo, {view: 'graph'}), {view: 'graph', mode: 'project'});
  assert.deepEqual(viewState(demo, {view: 'list'}), {view: 'list', mode: 'project'});
  assert.deepEqual(viewState({schema_version: 1}, {view: 'graph'}), {view: 'graph', mode: 'worktree'});
  const listed = {view: 'list', mode: 'worktree'};
  const grouped = {view: 'graph', mode: 'run'};
  assert.deepEqual(viewState(demo, listed), listed);
  assert.deepEqual(viewState(demo, grouped), grouped);
});
test('bundled demo snapshot shares full task keys through the existing graph model', () => {
  const demoPath = path.join(__dirname, '../opena2a/demo_snapshot.json');
  assert.equal(fs.existsSync(demoPath), true, 'missing opena2a/demo_snapshot.json');
  const demo = JSON.parse(fs.readFileSync(demoPath, 'utf8'));
  assert.equal(demo.demo, true);
  assert.equal(demo.schema_version, 1);
  assert.ok(demo.agents.length >= 12 && demo.agents.length <= 16);
  const projects = new Set();
  const byTask = new Map();
  for (const agent of demo.agents) {
    assert.equal(String(agent.worktree_path).includes('/home/'), false);
    for (const membership of agent.memberships || []) {
      projects.add(membership.project.id);
      assert.equal(membership.task.key.length, 4);
      const key = JSON.stringify(membership.task.key);
      if (!byTask.has(key)) byTask.set(key, []);
      byTask.get(key).push(JSON.stringify(agent.key));
    }
  }
  assert.equal(projects.size, 3);
  const shared = [...byTask.values()].find(group => new Set(group).size >= 2);
  assert.ok(shared, 'expected one full task key shared by two agents');
  assert.equal(build(demo, {}, {mode: 'project', showTaskLinks: true}).relations.length, 0);
  const focused = build(demo, {}, {mode: 'project', focusedAgentId: shared[0], showTaskLinks: true});
  assert.equal(focused.mode, 'project');
  assert.ok(focused.relations.length >= 1);
  assert.equal(focused.relations[0].type, 'shared_task_assignment');
  assert.equal(focused.relations[0].eventTime, null);
  assert.match(focused.relations[0].explanation, /不证明/);
  assert.equal(new Set(focused.agents.map(agent => JSON.stringify(agent.key))).size, focused.agents.length);
});
