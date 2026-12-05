/* SVG presentation only: model owns identities, memberships and relations. */
function createGraphView(container, details, onSelection) {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(NS, 'svg');
  svg.id = 'graph-svg';
  svg.setAttribute('aria-label', 'Agent 关系图，登记信息不表示在线');
  svg.setAttribute('role', 'group');
  svg.style.width = '100%';
  svg.style.height = '560px';
  svg.style.touchAction = 'none';
  const stage = document.createElementNS(NS, 'g');
  svg.append(stage);
  container.replaceChildren(svg);
  details.setAttribute('aria-live', 'polite');
  const collapsed = new Set();
  const layouts = new Map();
  let model, mode, selection, scale = 1, offsetX = 20, offsetY = 20, drag;
  const text = value => typeof value === 'object' ? JSON.stringify(value) : String(value ?? '未提供');
  function element(tag, attrs = {}, value) {
    const el = document.createElementNS(NS, tag);
    for (const [key, val] of Object.entries(attrs)) el.setAttribute(key, val);
    if (value !== undefined) el.textContent = text(value);
    return el;
  }
  function activate(el, action) {
    el.setAttribute('tabindex', '0');
    el.setAttribute('role', 'button');
    el.addEventListener('click', event => {event.stopPropagation(); action();});
    el.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') {event.preventDefault(); event.stopPropagation(); action();}
    });
  }
  function field(label, value) {
    const row = document.createElement('p');
    const strong = document.createElement('strong');
    strong.textContent = label + '：';
    row.append(strong, document.createTextNode(text(value)));
    row.style.overflowWrap = 'anywhere';
    details.append(row);
  }
  function showDetails() {
    const pinHadFocus = details.contains(document.activeElement) && document.activeElement.dataset.action === 'pin';
    details.replaceChildren();
    if (selection?.type === 'relation') {
      const relation = model.relations.find(r => r.id === selection.id);
      if (!relation) {selection = undefined; field('提示', '所选关联已退出当前范围或来源分类已变化。'); return;}
      field('关系', relation.label);
      field('说明', '显式关联，不证明已经执行或发生通信');
      field('事件时间', relation.eventTime ?? '未提供');
      field('双方完整身份', [relation.source, relation.target]);
      for (const task of relation.tasks) {
        field('完整 Task', task.key); field('Task 标题', task.title);
        field('来源端原引用', task.sourceOrigins); field('目标端原引用', task.targetOrigins);
      }
    } else if (selection?.type === 'group') {
      const group = model.groups.find(g => g.id === selection.id);
      if (!group) {selection = undefined; field('提示', '所选框已退出当前范围。'); return;}
      field('分组', group.label); field('完整分组身份', group.id);
      field('语义成员数', group.memberIds.length); field('实际承载数', group.anchorIds.length);
    } else {
      const node = model.nodes.find(n => n.id === model.focusedAgentId);
      if (!node) {
        selection = undefined;
        field('提示', [...(model.messages || []), ...(model.notifications || []).map(n=>n.message)].join(' ') || '选择 Agent 查看完整身份与归属。登记与历史信息不表示在线。');
        return;
      }
      const agent = node.agent;
      field('完整身份', agent.key); field('名称', agent.name); field('品牌', agent.brand);
      field('模型', agent.model ?? '未提供'); field('Effort', agent.effort ?? '未提供');
      field('Session ID', agent.session_id ?? '未提供'); field('Orca Session ID', agent.orca_session_id ?? '未提供');
      field('Orca 项目', agent.project ?? '未提供'); field('分支', agent.branch ?? '未提供');
      field('绑定状态', agent.binding_state ?? '未提供');
      field('角色', agent.role); field('描述', agent.description);
      field('观测时间', agent.observed_at); field('宿主分类', agent.host_status);
      field('登记目录', agent.worktree_path);
      const source = (model.sources || []).find(s=>s.authority_id === agent.key[0] && s.profile_id === agent.key[1]);
      field('来源状态', source?.status); field('上次成功读取', source?.last_success_at);
      const label = document.createElement('label');
      label.textContent = '承载分组 '; const select = document.createElement('select');
      select.dataset.action = 'pin'; select.setAttribute('aria-label', '选择 Agent 承载分组');
      for (const id of node.groupIds) {
        const option = document.createElement('option'); option.value = id;
        option.textContent = model.groups.find(g=>g.id === id)?.label || id;
        option.selected = id === node.anchorGroupId; select.append(option);
      }
      select.addEventListener('change', ()=>onSelection({type:'pin', agentId:node.id, groupId:select.value, mode:model.mode}));
      label.append(select); details.append(label);
      if (pinHadFocus) select.focus({preventScroll:true});
      field('全部归属', agent.memberships || []);
      for (const membership of agent.memberships || []) {
        field('Project', membership.project); field('完整 Run', membership.run);
        field('完整 Task', membership.task); field('任务执行目录', membership.worktree_path);
        field('原引用', membership.origin_ref);
      }
      for (const notification of model.notifications || []) field('提示', notification.message);
    }
  }
  function viewport() {stage.setAttribute('transform', `translate(${offsetX} ${offsetY}) scale(${scale})`);}
  function fit() {
    const boxes = [...layouts.values()];
    const width = Math.max(300, ...boxes.map(b=>b.x+b.width));
    const height = Math.max(180, ...boxes.map(b=>b.y+b.height));
    scale = Math.min(1, (container.clientWidth || 800)/ (width+40), 520/(height+40));
    offsetX = 20; offsetY = 20; viewport();
  }
  function initialViewport() {
    fit();
    // Start with readable cards; explicit fit still shows the whole graph.
    scale=Math.max(scale,Math.min(1,Math.max(0.6,((container.clientWidth || 800)-40)/466)));
    viewport();
  }
  function render() {
    const active = document.activeElement;
    const focus = svg.contains(active) ? {cls:active.getAttribute('class'), id:active.dataset.agentId || active.dataset.groupId || active.dataset.relationId, action:active.dataset.action} : null;
    stage.replaceChildren();
    const positions = new Map();
    const highlighted = new Set(model.focusedAgentId ? [model.focusedAgentId] : []);
    for (const relation of model.relations) {highlighted.add(relation.source); highlighted.add(relation.target);}
    for (const group of model.groups) {
      const box = layouts.get(group.id);
      const isClosed = collapsed.has(group.id);
      const g = element('g', {class:'graph-group', 'data-group-id':group.id, transform:`translate(${box.x} ${box.y})`, 'aria-label':`${group.label}，语义成员 ${group.memberIds.length}，承载 ${group.anchorIds.length}`});
      g.setAttribute('data-dimmed', String(Boolean(model.focusedAgentId) && !group.anchorIds.some(id=>highlighted.has(id))));
      if(selection?.type==='group' && selection.id===group.id) g.setAttribute('data-selected','true');
      g.append(element('title', {}, group.label));
      g.append(element('rect', {width:box.width,height:isClosed?80:box.height,rx:12,fill:'#f4f6fa',stroke:'#8794aa'}));
      g.append(element('text',{x:12,y:24,fill:'#243047'},group.label.length>48?group.label.slice(0,48)+'…':group.label));
      g.append(element('text',{x:12,y:46,'font-size':12},`语义成员 ${group.memberIds.length} · 承载 ${group.anchorIds.length}`));
      activate(g, ()=>{selection={type:'group',id:group.id}; showDetails(); render();});
      const collapse = element('text',{x:12,y:68,'data-action':'collapse','data-group-id':group.id,'aria-label':`${isClosed?'展开':'折叠'} ${group.label}`},isClosed?'展开':'折叠');
      activate(collapse, ()=>{
        if (collapsed.has(group.id)) {collapsed.delete(group.id); render(); return;}
        collapsed.add(group.id);
        if (group.anchorIds.includes(model.focusedAgentId)) {
          selection=undefined;
          onSelection({type:'clear-focus', message:'已折叠所选 Agent 的承载框，聚焦和详情已清除。'});
          field('提示', '已折叠所选 Agent 的承载框，聚焦和详情已清除。');
        } else render();
      });
      const filter = element('text',{x:90,y:68,'data-action':'group-filter','data-group-id':group.id,'aria-label':`筛选 ${group.label} 成员`},'筛选成员');
      activate(filter, ()=>onSelection({type:'group-filter',groupId:group.id}));
      g.append(collapse,filter); stage.append(g);
      group.anchorIds.forEach((id,index)=>positions.set(id,{x:box.x+14+(index%2)*226,y:box.y+90+Math.floor(index/2)*94,hidden:isClosed}));
    }
    const relations = element('g'); stage.append(relations);
    for (const relation of model.relations) {
      const source = positions.get(relation.source), target = positions.get(relation.target);
      if (!source || !target || source.hidden || target.hidden) continue;
      const g = element('g',{class:'graph-relation','data-relation-id':relation.id,'aria-label':`${relation.label}，${relation.source} 与 ${relation.target}，显式关联不证明执行或通信`});
      const attrs = {x1:source.x+104,y1:source.y+35,x2:target.x+104,y2:target.y+35};
      g.append(element('line',{...attrs,stroke:'#62759a','stroke-width':2,opacity:0.45}));
      g.append(element('line',{...attrs,stroke:'transparent','stroke-width':16}));
      g.append(element('text',{x:(source.x+target.x)/2+104,y:(source.y+target.y)/2+25,'font-size':12,fill:'#405476'},relation.label));
      if(selection?.type==='relation'&&selection.id===relation.id) g.setAttribute('data-selected','true');
      activate(g,()=>{selection={type:'relation',id:relation.id}; showDetails(); render();}); relations.append(g);
    }
    for (const node of model.nodes) {
      const pos=positions.get(node.id); if(!pos) continue;
      const g=element('g',{class:'graph-node','data-agent-id':node.id,transform:`translate(${pos.x} ${pos.y})`,'aria-label':`${node.agent.name}，${node.agent.brand || ''}，${node.agent.role || ''}，完整身份 ${node.id}`});
      if(pos.hidden) g.setAttribute('display','none');
      const selected=node.id===model.focusedAgentId;
      g.setAttribute('data-selected',String(selected));
      g.setAttribute('data-dimmed',String(Boolean(model.focusedAgentId) && !highlighted.has(node.id)));
      g.append(element('title',{},`${node.id} · ${node.agent.name} · ${node.agent.brand || ''} · ${node.agent.role || ''}`));
      g.append(element('rect',{width:210,height:78,rx:8,fill:selected?'#e4edff':'#fff',stroke:selected?'#315da9':'#9ba7b9','stroke-width':selected?3:1}));
      g.append(element('text',{x:10,y:23},String(node.agent.name || '').slice(0,25)));
      g.append(element('text',{x:10,y:44,'font-size':12},`${node.agent.brand || ''} · ${node.agent.role || ''}`.slice(0,30)));
      g.append(element('text',{x:10,y:65,'font-size':11},node.groupIds.length>1?`另属 ${node.groupIds.length-1} 个分组`:'登记信息 · 非在线状态'));
      activate(g,()=>{selection={type:'node',id:node.id}; collapsed.delete(node.anchorGroupId); onSelection({type:'focus',agentId:node.id});}); stage.append(g);
    }
    viewport();
    if(focus) {
      const restored=[...stage.querySelectorAll('[tabindex]')].find(el=>el.getAttribute('class')===focus.cls && (el.dataset.agentId||el.dataset.groupId||el.dataset.relationId)===focus.id && el.dataset.action===focus.action);
      restored?.focus({preventScroll:true});
    }
  }
  function update(next) {
    const changedMode=mode!==next.mode; model=next; mode=next.mode;
    if(changedMode) {layouts.clear(); collapsed.clear(); selection=undefined;}
    for(const id of [...layouts.keys()]) if(!model.groups.some(g=>g.id===id)) layouts.delete(id);
    let bottom=0;
    for(const group of model.groups) {
      const previous=layouts.get(group.id);
      const height=100+Math.max(1,Math.ceil(group.anchorIds.length/2))*94;
      const box={x:previous?.x??0,y:previous?.y??bottom,width:466,height};
      // Preserve existing locations unless a changed group would overlap its neighbour.
      if(box.y<bottom) box.y=bottom;
      layouts.set(group.id,box); bottom=box.y+box.height+24;
    }
    const node=model.nodes.find(n=>n.id===model.focusedAgentId);
    if(node) collapsed.delete(node.anchorGroupId);
    render(); showDetails(); if(changedMode) initialViewport();
  }
  function clearSelection() {selection=undefined; onSelection({type:'clear-focus'});}
  function clearOnEscape(event) {if(event.key==='Escape'){event.preventDefault(); clearSelection();}}
  svg.addEventListener('keydown',clearOnEscape);
  details.addEventListener('keydown',clearOnEscape);
  svg.addEventListener('pointerdown',event=>{
    if(event.target.closest('[tabindex]')) return;
    drag={x:event.clientX,y:event.clientY}; svg.setPointerCapture(event.pointerId);
  });
  svg.addEventListener('pointermove',event=>{if(drag){offsetX+=event.clientX-drag.x;offsetY+=event.clientY-drag.y;drag={x:event.clientX,y:event.clientY};viewport();}});
  svg.addEventListener('pointerup',()=>{drag=undefined;});
  svg.addEventListener('pointercancel',()=>{drag=undefined;});
  return {update,fit,clearSelection,zoom(factor){scale=Math.max(0.15,Math.min(4,scale*factor));viewport();},pan(dx,dy){offsetX+=dx;offsetY+=dy;viewport();}};
}
