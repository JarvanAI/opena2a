document.addEventListener('DOMContentLoaded', () => {
  const $ = (id) => document.getElementById(id);
  const filters = { project: '', run: '', worktree: '', orca_project: '', brand: '', role: '', binding_state: '' };
  const agentSelects = [
    ['worktree', 'worktree-filter', '全部登记工作目录'],
    ['orca_project', 'orca-project-filter', '全部 Orca 项目'],
    ['brand', 'brand-filter', '全部品牌'],
    ['role', 'role-filter', '全部角色'],
    ['binding_state', 'state-filter', '全部绑定状态'],
  ];
  const expandedAgents = new Set();
  let snapshot = null;
  let loading = false;
  let view = 'list';
  let viewSelection = null;
  const graphOptions = { mode: 'worktree', search: '', groupId: '', pinnedGroups: {}, focusedAgentId: null, showTaskLinks: true };
  const graphView = createGraphView($('graph-container'), $('graph-details'), (action) => {
    if (action.type === 'focus') { graphOptions.focusedAgentId = action.agentId; $('graph-notice').textContent = ''; }
    if (action.type === 'group-filter') graphOptions.groupId = action.groupId;
    if (action.type === 'pin') {
      graphOptions.pinnedGroups[action.mode] ||= {};
      graphOptions.pinnedGroups[action.mode][action.agentId] = action.groupId;
    }
    if (action.type === 'clear-focus') {
      graphOptions.focusedAgentId = null;
      $('graph-notice').textContent = action.message || '已清除选择与同 Task 关联线。';
    }
    render();
  });

  function node(tag, className, value) {
    const item = document.createElement(tag);
    if (className) item.className = className;
    if (value !== undefined) item.textContent = value;
    return item;
  }

  function show(value) {
    return value === null || value === undefined || value === '' ? '未知' : String(value);
  }

  function time(value) {
    if (!value) return '未知';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { hour12: false });
  }

  function runLabel(run) {
    if (!run) return '未关联';
    return `${show(run.title)} · ${JSON.stringify(run.key)}`;
  }

  function taskLabel(task, includeRun = false) {
    if (!task) return '未关联';
    const label = `${show(task.title)} · ${task.key[3]}`;
    if (!includeRun) return label;
    return `${label} · ${JSON.stringify(task.key.slice(0, 3))}`;
  }

  function uniqueLabels(memberships, key, label, fallback = '未关联') {
    const values = new Map();
    for (const membership of memberships) {
      const item = membership[key];
      if (item) values.set(JSON.stringify(key === 'project' ? [item.id] : item.key), label(item));
    }
    return values.size ? [...values.values()].join('；') : fallback;
  }

  function addField(parent, name, value, { code = false } = {}) {
    const row = node('div', 'detail-field');
    const dd = node('dd', '');
    if (code && value !== null && value !== undefined && value !== '') {
      dd.append(node('code', 'session-id', String(value)));
    } else {
      dd.textContent = show(value);
    }
    row.append(node('dt', '', name), dd);
    parent.append(row);
  }

  function makeAgent(agent) {
    const details = node('details', 'agent');
    details.dataset.agentKey = JSON.stringify(agent.key);
    details.open = expandedAgents.has(details.dataset.agentKey);
    const summary = node('summary', 'agent-summary');
    const matches = visibleMemberships(agent, filters);
    const memberships = filters.project || filters.run ? matches : (agent.memberships || []);
    const model = agent.model && (agent.effort ? `${agent.model} (${agent.effort})` : agent.model);
    const project = uniqueLabels(memberships, 'project', (item) => `${item.name} · ${item.id}`, agent.project || '未关联');
    const columns = [
      ['Agent', agent.name],
      ['品牌 / 模型', model ? `${agent.brand} · ${model}` : agent.brand],
      ['角色', agent.role || '未提供'],
      ['Project / 分支', agent.branch ? `${project} · ${agent.branch}` : project],
      ['Run', uniqueLabels(memberships, 'run', runLabel)],
      ['Task', uniqueLabels(memberships, 'task', (task) => taskLabel(task, !filters.run))],
      ['登记目录', agent.worktree_path || '未知'],
    ];
    for (const [label, value] of columns) {
      const cell = node('span', 'agent-cell');
      cell.append(node('small', '', label), node('span', '', value));
      if (label === 'Agent') cell.append(node('em', 'scope', `${agent.key[0]} / ${agent.key[1]}`));
      if (label === '角色' && agent.binding_state) cell.append(node('em', 'scope', `绑定状态 · ${agent.binding_state}`));
      if (label === 'Project / 分支' && agent.workspace && agent.workspace !== agent.project) {
        cell.append(node('em', 'scope', `Workspace · ${agent.workspace}`));
      }
      summary.append(cell);
    }
    details.append(summary);

    const body = node('div', 'agent-detail');
    const identity = node('dl', 'detail-grid');
    addField(identity, '完整注册身份', JSON.stringify(agent.key));
    addField(identity, '宿主归属', agent.host_status === 'local' ? '本机' : '主机未知');
    addField(identity, '品牌', agent.brand);
    addField(identity, '模型', agent.model);
    addField(identity, 'Effort', agent.effort);
    addField(identity, 'Session ID', agent.session_id, { code: true });
    addField(identity, 'Orca Session ID', agent.orca_session_id, { code: true });
    addField(identity, 'Orca 项目', agent.project);
    addField(identity, 'Workspace', agent.workspace);
    addField(identity, '分支', agent.branch);
    addField(identity, '绑定状态', agent.binding_state);
    addField(identity, '角色', agent.role);
    addField(identity, '描述', agent.description);
    addField(identity, '来源观测时间', time(agent.observed_at));
    addField(identity, '登记工作目录', agent.worktree_path || '未知');
    body.append(identity);

    body.append(node('h4', '', '全部已登记执行关联'));
    if (!(agent.memberships || []).length) {
      body.append(node('p', 'muted', '未关联 Project、Run 或 Task。'));
    } else {
      if (filters.project || filters.run) body.append(node('p', 'muted', '上方摘要按当前筛选显示；下方保留该 Agent 的全部关联，每条 Run 独立标注。'));
      const list = node('div', 'membership-list');
      for (const membership of agent.memberships) {
        const item = node('dl', 'membership');
        addField(item, 'Project', `${membership.project.name} · ${membership.project.id}`);
        addField(item, 'Run', runLabel(membership.run));
        addField(item, 'Task', taskLabel(membership.task));
        addField(item, '执行工作目录', membership.worktree_path || '未提供');
        addField(item, '关联来源引用', membership.origin_ref);
        list.append(item);
      }
      body.append(list);
    }
    details.append(body);
    return details;
  }

  function fillSelect(select, values, selected, placeholder) {
    select.replaceChildren();
    const all = node('option', '', placeholder);
    all.value = '';
    select.append(all);
    for (const [value, label] of values) {
      const option = node('option', '', label);
      option.value = value;
      select.append(option);
    }
    if (selected && !values.has(selected)) {
      const missing = node('option', '', `已选项暂不在当前读取结果：${selected}`);
      missing.value = selected;
      select.append(missing);
    }
    select.value = selected;
  }

  function renderFilters(agents) {
    const projects = new Map();
    const runs = new Map();
    const visible = agents.filter(agent => agent.host_status !== 'remote');
    for (const agent of visible) {
      for (const membership of agent.memberships || []) {
        const project = membership.project;
        projects.set(JSON.stringify([project.id]), `${project.name} · ${project.id}`);
        if (membership.run && (!filters.project || filters.project === JSON.stringify([project.id]))) {
          runs.set(JSON.stringify(membership.run.key), runLabel(membership.run));
        }
      }
    }
    fillSelect($('project-filter'), projects, filters.project, '全部 Project');
    fillSelect($('run-filter'), runs, filters.run, '全部 Run');
    for (const [key, id, placeholder] of agentSelects) {
      const values = new Map();
      for (const agent of visible) {
        const value = agent[directoryAgentFields[key]];
        if (value) values.set(value, value);
      }
      fillSelect($(id), values, filters[key], placeholder);
    }
  }

  function renderSources(data) {
    const sources = data.sources || [];
    const ok = sources.filter((item) => item.status === 'ok').length;
    const stale = sources.filter((item) => item.status === 'stale').length;
    const error = sources.filter((item) => item.status === 'error').length;
    $('coverage').textContent = sources.length && ok === sources.length
      ? `所接 ${sources.length} 个配置来源本次读取成功。统计仅覆盖这些来源，不代表全机 Agent。`
      : `所接 ${sources.length} 个配置来源：本次成功 ${ok}，保留上次成功记录 ${stale}，读取失败 ${error}。统计仅反映可见记录。`;
    $('checked-at').textContent = `最近读取尝试：${time(data.checked_at)}`;
    const list = $('source-list');
    list.replaceChildren();
    for (const source of sources) {
      const item = node('li', `source source-${source.status}`);
      const state = { ok: '本次成功', stale: '陈旧：保留上次成功记录', error: '读取失败' }[source.status] || source.status;
      item.append(node('strong', '', `${source.authority_id} / ${source.profile_id}`));
      item.append(node('span', '', `${state} · 上次成功：${time(source.last_success_at)}`));
      if (source.error_code) item.append(node('code', '', source.error_code));
      list.append(item);
    }
    const classification = data.classification || {};
    const classificationText = {
      ok: '执行关联文件本次读取成功。',
      error: '执行关联文件读取失败；名册仍可显示，当前没有有效执行关联。',
      'not-configured': '未配置执行关联文件。',
    }[classification.status] || '执行关联状态未知。';
    $('classification').textContent = classification.error_code
      ? `${classificationText} 错误码：${classification.error_code}` : classificationText;
  }

  function renderList(container, agents, emptyMessage) {
    container.replaceChildren();
    if (!agents.length) {
      container.append(node('p', 'empty', emptyMessage));
      return;
    }
    for (const agent of agents) container.append(makeAgent(agent));
  }

  function render() {
    if (!snapshot) return;
    const active = document.activeElement;
    const focusedAgentKey = active?.tagName === 'SUMMARY' && active.parentElement?.matches('details.agent')
      ? active.parentElement.dataset.agentKey : null;
    for (const details of document.querySelectorAll('.agent-list details.agent')) {
      if (details.open) expandedAgents.add(details.dataset.agentKey);
      else expandedAgents.delete(details.dataset.agentKey);
    }
    const model = buildGraphModel(snapshot, filters, graphOptions);
    for (const notification of model.notifications) {
      if (notification.type === 'pin-invalid') delete graphOptions.pinnedGroups[graphOptions.mode]?.[notification.agentId];
      if (notification.type === 'focus-invalid') graphOptions.focusedAgentId = null;
    }
    if (model.notifications.length) $('graph-notice').textContent = model.notifications.map(item => item.message).join(' ');
    const agents = (snapshot.agents || []).map(agent => snapshot.classification?.status === 'ok' ? agent : { ...agent, memberships: [] });
    const filtered = model.agents;
    $('group-filter-chip').hidden = !graphOptions.groupId;
    $('group-filter-label').textContent = graphOptions.groupId
      ? `框成员筛选：${model.groups.find(group => group.id === graphOptions.groupId)?.label || graphOptions.groupId}` : '';
    $('graph-messages').textContent = model.messages.join(' ');
    if (view === 'graph') {
      graphView.update(model);
    }
    const local = filtered.filter((agent) => agent.host_status === 'local');
    const unknown = filtered.filter((agent) => agent.host_status === 'unknown');
    const total = snapshot.counts || {};
    $('metric-local').textContent = String(total.local_registered ?? 0);
    $('metric-unknown').textContent = String(total.host_unknown ?? 0);
    $('metric-matched').textContent = `${local.length} 本机 · ${unknown.length} 未知`;
    $('metric-remote').textContent = String(total.remote_excluded ?? 0);
    $('local-count').textContent = String(local.length);
    $('unknown-count').textContent = String(unknown.length);
    renderSources(snapshot);
    renderFilters(agents);
    const selected = Object.values(filters).some(Boolean) || graphOptions.search || graphOptions.groupId;
    const complete = (snapshot.sources || []).length > 0 && snapshot.sources.every((source) => source.status === 'ok');
    const empty = selected ? '当前筛选无匹配的 Agent。' : complete ? '已接来源中没有此类登记 Agent。' : '当前没有可显示记录；请查看上方来源状态。';
    renderList($('local-list'), local, empty);
    renderList($('unknown-list'), unknown, empty);
    if (focusedAgentKey) {
      for (const details of document.querySelectorAll('.agent-list details.agent')) {
        if (details.dataset.agentKey === focusedAgentKey) {
          details.querySelector('summary').focus({ preventScroll: true });
          break;
        }
      }
    }
    $('selection-note').textContent = selected ? '本机与主机未知数量按完整注册身份去重。' : '默认展示本机和主机未知的注册记录。已注册不等于在线。';
    $('unresolved').textContent = snapshot.unresolved_assignments
      ? `另有 ${snapshot.unresolved_assignments} 条执行关联未匹配到所接名册，未计为 Agent。` : '';
  }

  async function refresh() {
    if (loading) return;
    loading = true;
    $('refresh-button').disabled = true;
    $('refresh-button').textContent = '读取中…';
    try {
      const response = await fetch('/api/directory', { cache: 'no-store' });
      if (!response.ok) throw new Error('HTTP');
      const data = await response.json();
      if (data.schema_version !== 1 || !Array.isArray(data.sources) || !Array.isArray(data.agents)) throw new Error('格式');
      snapshot = data;
      const initialView = directoryViewState(snapshot, viewSelection);
      view = initialView.view;
      graphOptions.mode = initialView.mode;
      viewSelection = initialView;
      $('demo-banner').hidden = snapshot.demo !== true;
      $('graph-mode').value = graphOptions.mode;
      updateView();
      $('connection').textContent = '';
      $('connection').className = 'connection';
      render();
    } catch (_) {
      $('connection').textContent = snapshot
        ? '连接失败。以下保留上次读取的快照，数据已陈旧；请检查本地服务。'
        : '连接失败。尚无可显示快照；请检查本地服务。';
      $('connection').className = 'connection connection-error';
      if (!snapshot) {
        const message = '首次连接失败，尚无可显示快照；不能据此判断没有登记 Agent。';
        renderList($('local-list'), [], message);
        renderList($('unknown-list'), [], message);
        $('graph-messages').textContent = message;
      }
    } finally {
      loading = false;
      $('refresh-button').disabled = false;
      $('refresh-button').textContent = '立即刷新';
    }
  }

  $('project-filter').addEventListener('change', (event) => {
    filters.project = event.target.value;
    filters.run = '';
    render();
  });
  $('run-filter').addEventListener('change', (event) => { filters.run = event.target.value; render(); });
  for (const [key, id] of agentSelects) {
    $(id).addEventListener('change', (event) => { filters[key] = event.target.value; render(); });
  }
  $('reset-filters').addEventListener('click', () => {
    for (const key of Object.keys(filters)) filters[key] = '';
    graphOptions.search = '';
    graphOptions.groupId = '';
    $('agent-search').value = '';
    render();
  });
  $('agent-search').addEventListener('input', event => { graphOptions.search = event.target.value; render(); });
  $('clear-group-filter').addEventListener('click', () => { graphOptions.groupId = ''; render(); });
  $('graph-mode').addEventListener('change', event => {
    graphOptions.mode = event.target.value;
    viewSelection = { view, mode: graphOptions.mode };
    if (graphOptions.groupId) {
      graphOptions.groupId = '';
      $('graph-notice').textContent = '分组模式已变化，已清除原框成员筛选。';
    }
    render();
  });
  $('show-task-links').addEventListener('change', event => { graphOptions.showTaskLinks = event.target.checked; render(); });
  function updateView() {
    $('list-view').hidden = view !== 'list';
    $('graph-view').hidden = view !== 'graph';
    document.querySelectorAll('[data-view]').forEach(item => item.setAttribute('aria-pressed', String(item.dataset.view === view)));
  }
  document.querySelectorAll('[data-view]').forEach(button => button.addEventListener('click', () => {
    view = button.dataset.view;
    viewSelection = snapshot ? { view, mode: graphOptions.mode } : { view };
    updateView();
    render();
  }));
  $('graph-fit').addEventListener('click', () => graphView.fit());
  $('graph-zoom-in').addEventListener('click', () => graphView.zoom(1.2));
  $('graph-zoom-out').addEventListener('click', () => graphView.zoom(1 / 1.2));
  document.querySelectorAll('[data-pan]').forEach(button => button.addEventListener('click', () => {
    const [dx, dy] = button.dataset.pan.split(',').map(Number);
    graphView.pan(dx, dy);
  }));
  $('clear-graph-focus').addEventListener('click', () => graphView.clearSelection());
  $('refresh-button').addEventListener('click', refresh);
  refresh();
  setInterval(refresh, 5000);
});
