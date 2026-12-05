/* Pure projections of the read-only directory snapshot; no DOM or network access. */
const directoryAgentFields = {
  worktree: 'worktree_path', orca_project: 'project', brand: 'brand', role: 'role', binding_state: 'binding_state',
};

function visibleMemberships(agent, filters) {
  return (agent.memberships || []).filter((membership) =>
    (!filters.project || JSON.stringify([membership.project.id]) === filters.project) &&
    (!filters.run || (membership.run && JSON.stringify(membership.run.key) === filters.run))
  );
}

function filterAgents(agents, filters) {
  const activeFields = Object.entries(directoryAgentFields).filter(([key]) => filters[key]);
  const found = new Map();
  for (const agent of agents) {
    if (agent.host_status === 'remote') continue;
    if (activeFields.some(([key, field]) => agent[field] !== filters[key])) continue;
    if ((filters.project || filters.run) && visibleMemberships(agent, filters).length === 0) continue;
    found.set(JSON.stringify(agent.key), agent);
  }
  return [...found.values()];
}

function buildGraphModel(snapshot, filters = {}, options = {}) {
  const mode = ['worktree', 'project', 'run'].includes(options.mode) ? options.mode : 'worktree';
  const notifications = [];
  const messages = [];
  const classified = snapshot.classification && snapshot.classification.status === 'ok';
  const agents = (snapshot.agents || []).map(agent => classified ? agent : {...agent, memberships: []});
  if (!classified) messages.push(snapshot.classification?.status === 'error' ? '分类错误：当前项目、运行和 Task 关联已清除。' : '分类未配置：没有显式执行关联。');
  if ((snapshot.sources || []).some(source => source.status !== 'ok')) messages.push('来源读取失败或陈旧：名册表示已读取范围或上次成功记录。');
  const search = String(options.search || '').toLowerCase();
  const compare = (a, b) => a < b ? -1 : a > b ? 1 : 0;
  const groupMap = new Map();
  const pins = options.pinnedGroups?.[mode] || {};
  let nodes = filterAgents(agents, filters).filter(agent => !search ||
    [agent.name, agent.brand, agent.role, agent.model, agent.project, agent.branch,
      agent.workspace, agent.effort, agent.session_id, agent.orca_session_id, agent.binding_state,
      agent.worktree_path, agent.description,
      JSON.stringify(agent.key.slice(0, 2)), `${agent.key[0]} / ${agent.key[1]}`]
      .some(value => String(value ?? '').toLowerCase().includes(search))
  ).map(agent => {
    const id = JSON.stringify(agent.key);
    const memberships = visibleMemberships(agent, filters);
    const qualifications = new Map();
    const qualify = (key, label) => qualifications.set(JSON.stringify(key), label);
    if (agent.host_status === 'unknown') qualify(['unknown', mode], '主机未知');
    else if (mode === 'worktree') {
      if (agent.worktree_path) qualify(['local', mode, agent.key[0], agent.key[1], agent.worktree_path], `${agent.worktree_path} · ${JSON.stringify(agent.key.slice(0, 2))}`);
    } else for (const membership of memberships) {
      if (mode === 'project' && membership.project?.id != null) qualify(['local', mode, membership.project.id], `${membership.project.name} · ${membership.project.id}`);
      if (mode === 'run' && membership.run) qualify(['local', mode, ...membership.run.key], `${membership.project.name} · ${membership.project.id} · ${membership.run.title} · ${JSON.stringify(membership.run.key)}`);
    }
    if (!qualifications.size) qualify(['local', mode, null], mode === 'worktree' ? '未提供登记目录' : `未关联 ${mode === 'project' ? 'Project' : 'Run'}`);
    const groupIds = [...qualifications.keys()].sort(compare);
    const pinned = pins instanceof Map ? pins.get(id) : pins[id];
    if (pinned && !groupIds.includes(pinned)) notifications.push({type: 'pin-invalid', agentId: id, message: '承载归属已变化，已恢复默认分组。'});
    const anchorGroupId = options.groupId && groupIds.includes(options.groupId) ? options.groupId : groupIds.includes(pinned) ? pinned : groupIds[0];
    for (const [groupId, label] of qualifications) if (!groupMap.has(groupId)) groupMap.set(groupId, {id: groupId, label, memberIds: [], anchorIds: []});
    return {id, agent, groupIds, anchorGroupId, memberships};
  });
  if (options.groupId) nodes = nodes.filter(node => node.groupIds.includes(options.groupId));
  nodes.sort((a, b) => compare(a.id, b.id));
  for (const node of nodes) {
    for (const groupId of node.groupIds) groupMap.get(groupId).memberIds.push(node.id);
    groupMap.get(node.anchorGroupId).anchorIds.push(node.id);
  }
  const groups = [...groupMap.values()].filter(group => group.memberIds.length).sort((a, b) => compare(a.id, b.id));
  const focus = nodes.find(node => node.id === options.focusedAgentId);
  const focusedAgentId = focus ? focus.id : null;
  if (options.focusedAgentId && !focus) notifications.push({type: 'focus-invalid', agentId: options.focusedAgentId, message: '所选 Agent 已不存在或退出筛选，已清除选择。'});
  const relations = [];
  if (focus && options.showTaskLinks) {
    // Index only the focused node's Tasks; never construct all pairs of Agents.
    const tasks = new Map();
    for (const membership of focus.memberships) if (membership.task) {
      const key = JSON.stringify(membership.task.key);
      if (!tasks.has(key)) tasks.set(key, {task: membership.task, origins: new Set()});
      tasks.get(key).origins.add(membership.origin_ref);
    }
    for (const node of nodes) {
      if (node.id === focus.id) continue;
      const shared = new Map();
      const endpoints = [focus.id, node.id].sort(compare);
      for (const membership of node.memberships) if (membership.task) {
        const key = JSON.stringify(membership.task.key);
        const focusedTask = tasks.get(key);
        if (!focusedTask) continue;
        if (!shared.has(key)) shared.set(key, {key: focusedTask.task.key, title: focusedTask.task.title, focusOrigins: focusedTask.origins, otherOrigins: new Set()});
        shared.get(key).otherOrigins.add(membership.origin_ref);
      }
      if (!shared.size) continue;
      const focusIsSource = endpoints[0] === focus.id;
      const relationTasks = [...shared.entries()].sort((a, b) => compare(a[0], b[0])).map(([, task]) => ({key: task.key, title: task.title,
        sourceOrigins: [...(focusIsSource ? task.focusOrigins : task.otherOrigins)].sort(compare),
        targetOrigins: [...(focusIsSource ? task.otherOrigins : task.focusOrigins)].sort(compare)}));
      relations.push({id: JSON.stringify(endpoints), source: endpoints[0], target: endpoints[1], tasks: relationTasks,
        type: 'shared_task_assignment', label: `同 Task 关联 · ${relationTasks.length} 个`, explanation: '显式关联，不证明已经执行或发生通信。', eventTime: null});
    }
  }
  relations.sort((a, b) => compare(a.id, b.id));
  if (!relations.length) messages.push('当前显式关联未形成同 Task 关系；通信事件尚未接入。');
  if (!nodes.length) messages.push(agents.length ? '当前筛选无匹配。' : (snapshot.sources || []).some(source => source.status !== 'ok') ? '首次读取失败：不能据此判断机器上没有 Agent。' : '当前读取范围的合法空名册。');
  return {mode, nodes, groups, relations, agents: nodes.map(node => node.agent), sources: snapshot.sources || [],
    counts: {...snapshot.counts, matched_local: nodes.filter(node => node.agent.host_status === 'local').length,
      matched_unknown: nodes.filter(node => node.agent.host_status === 'unknown').length, matched_total: nodes.length},
    focusedAgentId, notifications, messages};
}
/* Defaults apply once; subsequent polling preserves the user's view choice. */
function directoryViewState(snapshot, selection) {
  const defaults = snapshot.demo === true ? { view: 'graph', mode: 'project' } : { view: 'list', mode: 'worktree' };
  return { ...defaults, ...selection };
}
