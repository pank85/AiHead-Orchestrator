import {TerminalPane} from './terminal.js';

const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const state = {terminals:[], selected:null, open:[], split:false, views:new Map(), eventsPaused:false, skill:'aihead', part:'body', skillDetail:null, skills:[], models:{}, aihead:null};
const addr = t => String(t.address ?? t.addr ?? t.id ?? '');
const label = t => {
  const name=String(t.name || '').trim(); if(name) return name;
  const folder=String(t.cwd || '').replace(/\/+$/, '').split('/').pop();
  const agent=t.agent || t.foreground?.name || t.title || t.where;
  return [folder,agent].filter(Boolean).join(' · ') || addr(t);
};
const status = t => String(t.status?.state || (typeof t.status === 'string' ? t.status : null) || t.state || 'idle').toLowerCase();
const finished = t => t.state === 'finished' || t.finished === true || t.exit_code != null;
const text = (tag, value, className) => { const el=document.createElement(tag); el.textContent=String(value ?? ''); if(className) el.className=className; return el; };
const path = address => `/api/terminals/${encodeURIComponent(address)}`;
function notice(message) { $('#notice').textContent=message; }
async function api(url, method='GET', body) {
  const options={method, headers:{}}; if(body !== undefined) { options.headers['Content-Type']='application/json'; options.body=JSON.stringify(body); }
  const response=await fetch(url,options); let result; try { result=await response.json(); } catch { result={}; }
  if(!response.ok) throw new Error(result.error?.message || `${response.status} ${response.statusText}`); return result;
}
function action(fn) { return async event => { try { await fn(event); } catch(error) { notice(error.message); } }; }
function fields(form) { const result={}; for(const [key,value] of new FormData(form)) if(value !== '') result[key]=value; return result; }
function pretty(value) { return JSON.stringify(value, null, 2); }
function switchView(name) { $$('.view').forEach(el => {el.hidden=el.id!==`view-${name}`;}); $$('[data-view]').forEach(el=>{el.classList.toggle('active',el.dataset.view===name); if(el.dataset.view===name) el.setAttribute('aria-current','page'); else el.removeAttribute('aria-current');}); if(name==='terminals') requestAnimationFrame(()=>state.views.forEach(view=>view.resize())); if(name==='settings') {loadAihead();loadSkills();} if(name==='skills') {loadSkills();loadRuns();} $('#fleet').classList.remove('open'); $('#fleet-toggle').setAttribute('aria-expanded','false'); }
$$('[data-view]').forEach(el=>el.addEventListener('click',()=>switchView(el.dataset.view)));
$('#fleet-toggle').addEventListener('click',()=>{ const open=$('#fleet').classList.toggle('open'); $('#fleet-toggle').setAttribute('aria-expanded',String(open)); });
document.addEventListener('keydown',e=>{ if(e.altKey && /^[1-3]$/.test(e.key)) { e.preventDefault(); switchView(['terminals','skills','settings'][+e.key-1]); } else if(e.key==='/' && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName) && !document.activeElement.classList.contains('terminal-screen')) { e.preventDefault(); $('#fleet').classList.add('open'); $('#fleet-search').focus(); } else if(e.key==='Escape') { $('#fleet').classList.remove('open'); $('#fleet-toggle').setAttribute('aria-expanded','false'); $$('.events[open]').forEach(d=>d.open=false); } });
$$('[data-close]').forEach(button=>button.addEventListener('click',()=>button.closest('dialog').close()));
function openDialog(selector) { $(selector).showModal(); }
async function openLauncher(skill='') { await Promise.all([loadLauncherData(),populateHarnesses()]); const form=$('#spawn-form'); form.elements.skill.value=skill; updateLauncher(); openDialog('#spawn-dialog'); }
$('#spawn-open').onclick=$('#spawn-main').onclick=action(()=>openLauncher());
$('#open-aihead').onclick=action(()=>state.aihead?.terminal ? openTerminal(addr(state.aihead.terminal)) : openLauncher('aihead'));
$('#skill-launch').onclick=action(()=>openLauncher(state.skill));

function renderFleet() {
  const container=$('#fleet-list'); container.replaceChildren(); const query=$('#fleet-search').value.toLowerCase();
  const all=state.terminals, byId=new Map(all.map(t=>[addr(t),t]));
  const parentOf=t=>String(t.parent?.address || t.parent || '');
  const AiHead=t=>t.labels?.['aihead.role']==='head' || /aihead/i.test(`${t.name||''} ${t.agent||''}`);
  const inspector=t=>t.labels?.['herdr.role']==='inspector' || !!t.labels?.['aihead.view'];
  const matches=t=>JSON.stringify([label(t),addr(t),t.cwd,t.status,t.labels]).toLowerCase().includes(query);
  const live=all.filter(t=>!finished(t)), children=new Map();
  for(const t of live) {const p=parentOf(t);if(p && byId.has(p)) {if(!children.has(p)) children.set(p,[]);children.get(p).push(t);}}
  const groups=[['AiHead Sessions (Managing Workers)',[]],['Grouped Sessions (Parent → Children)',[]],['Standalone Terminals',[]],['Inspectors & Plans',[]],['Finished',[]]];
  const visited=new Set();
  function visit(t,depth,group) {const id=addr(t); if(visited.has(id)) return; visited.add(id); if(!inspector(t)) group.push([t,depth]); for(const c of children.get(id)||[]) visit(c,depth+1,group);}
  for(const t of live) if(AiHead(t) && !inspector(t)) visit(t,0,groups[0][1]);
  for(const t of live) if(!visited.has(addr(t)) && !inspector(t) && (children.get(addr(t))||[]).length && (!parentOf(t) || !byId.has(parentOf(t)) || finished(byId.get(parentOf(t))) || inspector(byId.get(parentOf(t))))) visit(t,0,groups[1][1]);
  for(const t of live) if(!visited.has(addr(t)) && !inspector(t) && (children.get(addr(t))||[]).length) visit(t,0,groups[1][1]);
  for(const t of live) if(!visited.has(addr(t)) && !inspector(t)) visit(t,0,groups[2][1]);
  for(const t of live) if(inspector(t)) groups[3][1].push([t,0]);
  if($('#show-finished').checked) for(const t of all.filter(finished)) groups[4][1].push([t,0]);
  for(const [name,items] of groups) {
    const visible=items.filter(([t])=>matches(t)); if(!visible.length) continue;
    const section=document.createElement(name==='Finished'?'details':'section');
    section.append(text(name==='Finished'?'summary':'div',`${name}  ${visible.length}`,'group-title'));
    for(const [t,depth] of visible) {
      const button=document.createElement('button'); button.title=addr(t); button.className=`fleet-row${addr(t)===state.selected?' selected':''}`; button.style.paddingLeft=`${.55+Math.min(depth,5)*.8}rem`;
      const heading=document.createElement('div'); heading.className='fleet-row-heading'; heading.append(text('strong',label(t)));
      const p=parentOf(t), parent=byId.get(p), role=AiHead(t)?'AiHead':p?`Child of ${parent?label(parent):p}`:'Standalone';
      heading.append(text('span',role,'fleet-badge')); button.append(heading);
      const detail=document.createElement('small'); detail.append(text('span',status(t),`status ${status(t).replace(/[^a-z]/g,'')}`));
      const folder=String(t.cwd||'').replace(/\/+$/,'').split('/').pop();
      const managed=AiHead(t)?`Manages ${(children.get(addr(t))||[]).length} sessions`:'';
      detail.append(document.createTextNode([managed,t.status?.kind||t.labels?.['status.kind'],t.status?.msg||t.labels?.['status.msg'],folder||addr(t)].filter(Boolean).join(' · ')));
      button.append(detail); button.onclick=()=>openTerminal(addr(t)); section.append(button);
    }
    container.append(section);
  }
  if(!container.children.length) container.append(text('p','No matching terminals.','fleet-empty'));
  $('#fleet-count').textContent=all.length; const select=$('#worker-parent'); const current=select.value; select.replaceChildren(new Option('Select terminal','')); for(const t of live) select.add(new Option(label(t),addr(t))); select.value=current;
}
async function refreshFleet() { const data=await api(`/api/terminals?all=${$('#show-finished').checked}`); state.terminals=data.terminals||[]; $('#hidden-count').textContent=data.hidden_finished?`(${data.hidden_finished} hidden)`:''; renderFleet(); }
$('#fleet-search').addEventListener('input',renderFleet); $('#show-finished').addEventListener('change',action(refreshFleet));
async function health() { try { const h=await api('/api/health'); const core=h.core||{}; const live=state.terminals.filter(t=>!finished(t)).length; $('#health').textContent=`${core.name||'HERDR CORE'}  ${core.version||''}\nUptime: ${core.uptime ?? core.uptime_seconds ?? '—'}  |  Live: ${live}  Finished: ${state.terminals.length-live}\n${(core.machines || []).length || 0} connected machines`; } catch(e) { $('#health').textContent=`Core unavailable: ${e.message}`; } }
function openTerminal(address) { if(!address) return; if(!state.open.includes(address)) state.open.push(address); state.selected=address; switchView('terminals'); renderFleet(); renderTerminals(); }
function renderTerminals() {
  const tabs=$('#terminal-tabs'); tabs.replaceChildren();
  for(const address of state.open) { const button=document.createElement('button'); const t=state.terminals.find(x=>addr(x)===address); button.setAttribute('role','tab'); button.setAttribute('aria-selected',String(address===state.selected)); button.textContent=label(t||{address}); button.onclick=()=>{state.selected=address;renderFleet();renderTerminals();}; button.addEventListener('keydown',e=>{if(e.key==='ArrowRight'||e.key==='ArrowLeft'){e.preventDefault();const i=state.open.indexOf(address), next=state.open[(i+(e.key==='ArrowRight'?1:-1)+state.open.length)%state.open.length];state.selected=next;renderTerminals(); $$('#terminal-tabs [role=tab]').find(b=>b.getAttribute('aria-selected')==='true')?.focus();}}); const close=text('span',' ×'); close.setAttribute('aria-label','Close tab'); close.onclick=e=>{e.stopPropagation();state.open=state.open.filter(a=>a!==address);if(state.selected===address)state.selected=state.open.at(-1)||null; renderTerminals();}; button.append(close); tabs.append(button); }
  const panes=$('#terminal-panes'); const shown=state.selected?[state.selected,...(state.split?state.open.filter(a=>a!==state.selected).slice(-1):[])]:[]; for(const [a,view] of state.views) if(!shown.includes(a)) {view.destroy();state.views.delete(a);} panes.replaceChildren(); panes.classList.toggle('split',state.split);
  if(!shown.length) panes.append(text('div','Select a terminal from the fleet to begin.','empty'));
  for(const address of shown) { let view=state.views.get(address); if(!view) { const pane=document.createElement('section'); pane.className='terminal-pane'; pane.setAttribute('role','tabpanel'); const head=document.createElement('div'); head.className='terminal-head'; const mode=text('span','CONNECTING'); const terminal=state.terminals.find(t=>addr(t)===address); const name=text('span',label(terminal||{address})); name.title=address; head.append(name,mode); pane.append(head); view=new TerminalPane(pane,address,m=>{mode.textContent=m==='pty'?'PTY LIVE':'SNAPSHOT FALLBACK';}); view.pane=pane; state.views.set(address,view); } panes.append(view.pane); requestAnimationFrame(() => view.resize()); }
  $('#terminal-controls').hidden=!state.selected; $('#layout-toggle').textContent=state.split?'Focus view':'Split view'; const t=state.terminals.find(x=>addr(x)===state.selected); $('#remove').disabled=!t||!finished(t); $('#keep').textContent=t?.keep?'Unkeep':'Keep';
}
$('#layout-toggle').onclick=()=>{state.split=!state.split;renderTerminals();};
async function terminalAction(endpoint,body={}) { if(!state.selected) return; await api(`${path(state.selected)}/${endpoint}`,'POST',body); notice(`${endpoint} sent to ${state.selected}`); await refreshFleet(); }
$('#send-form').onsubmit=action(async e=>{e.preventDefault();await terminalAction('send',{text:$('#send-text').value,force:$('#send-force').checked});$('#send-text').value='';});
$('#quick-keys').onclick=action(async e=>{const b=e.target.closest('[data-keys]');if(b) await terminalAction('keys',{keys:b.dataset.keys.split(',')});});
$('#interrupt').onclick=action(()=>terminalAction('interrupt'));
$('#keep').onclick=action(()=>{const t=state.terminals.find(x=>addr(x)===state.selected); return terminalAction('keep',{keep:!t?.keep});});
function addLabelRow(key='', value='') { const row=document.createElement('div'); row.className='label-row'; const k=document.createElement('input'), v=document.createElement('input'), remove=text('button','×'); k.placeholder='Key'; k.setAttribute('aria-label','Label key'); k.value=key; v.placeholder='Value'; v.setAttribute('aria-label','Label value'); v.value=value; remove.type='button'; remove.setAttribute('aria-label','Remove label'); remove.onclick=()=>row.remove(); row.append(k,v,remove); $('#label-rows').append(row); }
$('#label-add').onclick=()=>addLabelRow();
$('#labels').onclick=()=>{const t=state.terminals.find(x=>addr(x)===state.selected);$('#label-rows').replaceChildren(); for(const [k,v] of Object.entries(t?.labels||{})) addLabelRow(k,v); openDialog('#labels-dialog');};
$('#labels-form').onsubmit=action(async e=>{e.preventDefault();const labels={}; for(const row of $('#label-rows').children) {const [k,v]=row.querySelectorAll('input'); if(k.value.trim()) labels[k.value.trim()]=v.value;} await terminalAction('label',{labels});$('#labels-dialog').close();});
$('#kill').onclick=()=>openDialog('#kill-dialog'); $('#kill-confirm').onclick=action(async()=>{await terminalAction('kill');$('#kill-dialog').close();});
$('#remove').onclick=action(async()=>{const address=state.selected;await api(path(address),'DELETE');state.open=state.open.filter(a=>a!==address);state.selected=state.open.at(-1)||null;await refreshFleet();renderTerminals();});
async function loadLauncherData() { const [skills,head]=await Promise.all([api('/api/skills'),api('/api/aihead')]); state.skills=skills.skills||[]; state.models=head.available_models?.core||{}; state.aihead=head; }
function updateLauncherModels() { const form=$('#spawn-form'), models=state.models[form.elements.harness.value]||[]; const list=$('#spawn-model-options'); list.replaceChildren(); for(const item of Array.isArray(models)?models:Object.keys(models)) { const model=typeof item==='string'?item:item.model||item.id; if(model) list.append(new Option(model,model)); } }
function updateLauncher() { const form=$('#spawn-form'), skill=form.elements.skill.value, binding=state.skills.find(s=>s.name===skill)?.default_binding||{}; $('#spawn-shell').hidden=!!skill; $('#spawn-skill').hidden=!skill; $('#spawn-automode').hidden=skill!=='aihead'; $('#spawn-standalone').hidden=!skill||skill==='aihead'; form.elements.argv.required=!skill; form.elements.intent.required=!!skill&&skill!=='aihead'; form.elements.harness.value=binding.harness||''; form.elements.model.value=binding.model||''; form.elements.effort.value=binding.effort||''; $('#spawn-defaults').textContent=`Defaults for /${skill}: ${binding.harness||'auto'} · ${binding.model||'auto'} · ${binding.effort||'auto'} (you can override below)`; updateLauncherModels(); }
$('#spawn-form').elements.skill.onchange=updateLauncher; $('#spawn-form').elements.harness.onchange=updateLauncherModels;
$('#spawn-form').onsubmit=action(async e=>{e.preventDefault();const form=e.currentTarget, skill=form.elements.skill.value; let result; if(!skill) { const data={argv:form.elements.argv.value.split('\n').map(s=>s.trim()).filter(Boolean),keep:form.elements.keep.checked}; for(const key of ['cwd','name']) if(form.elements[key].value) data[key]=form.elements[key].value; result=await api('/api/terminals','POST',data); } else { const data={}; for(const key of ['harness','model','effort']) if(form.elements[key].value) data[key]=form.elements[key].value; if(skill==='aihead') {data.kind=data.harness;delete data.harness;if(form.elements.intent.value) data.task=form.elements.intent.value;data.automode=form.elements.automode.checked;result=await api('/api/aihead/ensure','POST',data);} else {data.skill=skill;data.intent=form.elements.intent.value;data.allow_standalone=form.elements.allow_standalone.checked;result=await api('/api/workflows/launch','POST',data);} } $('#spawn-dialog').close();await refreshFleet();if(result.address||result.terminal?.address) openTerminal(result.address||result.terminal.address);else notice(result.reason||result.state||'Launch did not return a terminal address'); });
async function templates() { try {const data=await api('/api/templates');const entries=data.templates||[];for(const t of Array.isArray(entries)?entries:Object.values(entries)) {const name=typeof t==='string'?t:t.name;if(!name)continue;const option=new Option(name,name);option.dataset.argv=JSON.stringify(t.argv||[]);$('#spawn-form').elements.template.add(option);}} catch {} }
$('#spawn-form').elements.template.onchange=e=>{try {const argv=JSON.parse(e.target.selectedOptions[0].dataset.argv||'[]');if(argv.length) e.target.form.elements.argv.value=argv.join('\n');} catch {}};

function display(value) { return value == null ? '—' : typeof value === 'object' ? Object.entries(value).map(([k,v])=>`${k}: ${display(v)}`).join(', ') : String(value); }
function table(container, headers, rows) { const wrap=document.createElement('div'); wrap.className='table-wrap'; const t=document.createElement('table'), head=document.createElement('thead'), hr=document.createElement('tr'), body=document.createElement('tbody'); for(const h of headers) hr.append(text('th',h)); head.append(hr); for(const values of rows) { const row=document.createElement('tr'); for(const v of values) row.append(text('td',display(v))); body.append(row); } t.append(head,body);wrap.append(t);container.append(wrap); }
function renderModels(data) { const node=$('#models'); node.replaceChildren(text('h4','Models & ratings')); const core=data.available_models?.core||{}; for(const [name, models] of Object.entries(core)) { const count=Array.isArray(models)?models.length:Object.keys(models||{}).length; node.append(text('span',`${name}: ${count} models`,'chip')); } node.append(text('p',`Ratings: ${data.ratings_count ?? 0} · Disabled: ${(data.disabled_harnesses||[]).join(', ') || 'none'}`)); const unrated=data.unrated_models||[]; if(Object.keys(unrated).length) node.append(text('p',`Unrated models: ${display(unrated)}`,'warning')); const list=$('#model-options'); list.replaceChildren(); for(const [h,models] of Object.entries(core)) for(const m of Array.isArray(models)?models:Object.keys(models||{})) { const model=typeof m==='string'?m:m.model||m.id; if(model) { list.append(new Option(model,model),new Option(`${h}:${model}`,`${h}:${model}`)); } } }
async function populateHarnesses() { const catalog=await api('/api/catalog'); const names=Object.keys(catalog.core_capabilities?.harnesses||{}); for(const select of $$('.harness-options')) { const old=select.value; select.replaceChildren(new Option('Default','')); for(const name of names) select.add(new Option(name,name)); select.value=old; } }
async function loadAihead() { try {const data=await api('/api/aihead');state.aihead=data;$('#open-aihead').textContent=data.running?'Open AiHead':'+ AiHead';const panel=$('#aihead-status');panel.replaceChildren(text('span',data.running?'Running':'Stopped',`chip ${data.running?'good':''}`)); const address=data.terminal ? addr(data.terminal) : ''; if(address) { const b=text('button',`Open terminal ${label(data.terminal)}`); b.title=address;b.type='button';b.onclick=()=>openTerminal(address);panel.append(b); } panel.append(text('p',`Binding: ${display(data.binding)} · Autonomy: ${display(data.autonomy)}`)); renderModels(data);$('#settings-form').elements.automode.checked=!!data.automode;$('#settings-form').elements.routing_profile.value=data.routing_profile||'balanced'; const list=$('#inspectors');list.replaceChildren();for(const t of data.inspectors||[]) {const b=text('button',label(t));b.onclick=()=>{ $('#reply-target').value=t.parent?.address||t.parent||addr(t);openTerminal(addr(t));};list.append(b);} if(!(data.inspectors||[]).length) list.append(text('p','No active inspectors.')); } catch(e){notice(e.message);} }
$('#ensure-form').onsubmit=action(async e=>{e.preventDefault();const data=fields(e.currentTarget);data.automode=e.currentTarget.elements.automode.checked;const result=await api('/api/aihead/ensure','POST',data);notice(`AiHead: ${result.state || 'ready'} (${result.address || 'unknown address'})`);await refreshFleet();await loadAihead();});
$('#objective-form').onsubmit=action(async e=>{e.preventDefault();await api('/api/aihead/send','POST',{text:$('#objective').value,force:$('#objective-force').checked});$('#objective').value='';notice('Directive sent.');});
$('#settings-form').onsubmit=action(async e=>{e.preventDefault();await api('/api/aihead/settings','PATCH',{automode:e.currentTarget.elements.automode.checked,routing_profile:e.currentTarget.elements.routing_profile.value});notice('Settings saved.');await loadAihead();});
function renderProposal(result) { const node=$('#proposal-result'); node.replaceChildren(); const gating=result.gating||result; if(typeof gating.valid==='boolean') node.append(text('span',gating.valid?'Valid':'Invalid',`chip ${gating.valid?'good':'warning'}`)); if(result.roles?.length) table(node,['Role','Harness','Model','Effort','Source'],result.roles.map(r=>[r.role,r.harness,r.model,r.effort,r.source])); for(const [title,items] of [['Deviations',result.deviations],['Errors',gating.errors],['Advisories',gating.advisories]]) if(items?.length) {node.append(text('h4',title));const list=document.createElement('ul');for(const item of items) list.append(text('li',display(item)));node.append(list);} }
for(const [id,url] of [['proposal-submit','/api/proposal'],['route-submit','/api/route/validate']]) $(`#${id}`).onclick=action(async()=>{const override=$('#proposal-input').value.trim(); const plan={workflow:$('#proposal-workflow').value,worker_mode:$('#proposal-mode').value}; for(const role of ['scout','architect','reviewer']) {const value=$(`#proposal-${role}`).value.trim();if(value) plan[role]=value;} const reason=$('#proposal-reason').value.trim(), reasons={}; if(reason) for(const key of ['workflow','worker_mode','scout','architect','reviewer']) reasons[key]=reason; const payload=override?JSON.parse(override):id==='proposal-submit'?{plan,planning_only:plan.workflow==='council',trivial:plan.workflow==='direct',reasons}:plan; renderProposal(await api(url,'POST',payload));});
$('#reply-form').onsubmit=action(async e=>{e.preventDefault();await api(`${path($('#reply-target').value)}/send`,'POST',{text:$('#reply-text').value,force:false});$('#reply-text').value='';notice('Reply sent.');});

function renderSquad(data) { const node=$('#squad');node.replaceChildren(); const squad=data.squad||{}, sources=data.sources||{}; const rows=[]; for(const role of ['scout','architect','reviewer']) {const b=squad[role]||{};rows.push([role,b.harness||b.kind,b.model,b.effort,sources[role]]);} const pool=squad.worker_pool||data.worker_pool||[]; for(const b of Array.isArray(pool)?pool:(pool.shortlist||pool.workers||[])) rows.push(['worker pool',b.harness||b.kind,b.model,b.effort,sources.worker_pool]);table(node,['Role','Harness','Model','Effort','Source'],rows); }
async function loadSkills() { try {const [skills,catalog,squad]=await Promise.all([api('/api/skills'),api('/api/catalog'),api('/api/squad?mode=core')]);state.skills=skills.skills||[];const buttons=$('#skill-buttons');buttons.replaceChildren();for(const item of skills.skills||[]) {const name=typeof item==='string'?item:item.name;const b=text('button',`/${name}`);b.title=item.description||'';b.onclick=()=>{state.skill=name;loadSkillDetail();};buttons.append(b);} const harnesses=catalog.core_capabilities?.harnesses||{}; const tbody=$('#capabilities');tbody.replaceChildren();const select=$('#skill-harness');const previous=select.value;select.replaceChildren(new Option('None',''));for(const [name,cap] of Object.entries(harnesses)) {select.add(new Option(name,name));const row=document.createElement('tr');for(const v of [name,cap.head_supported,cap.worker_supported,cap.prompt_delivery,cap.prompt_visibility,cap.route_verified])row.append(text('td',v??'—'));tbody.append(row);}select.value=previous;renderSquad(squad);await loadSkillDetail();}catch(e){notice(e.message);} }
async function loadSkillDetail() {try {const harness=$('#skill-harness').value;state.skillDetail=await api(`/api/skills/${encodeURIComponent(state.skill)}${harness?`?harness=${encodeURIComponent(harness)}`:''}`);renderSkill();}catch(e){notice(e.message);}}
function renderSkill() {$('#skill-description').textContent=state.skills.find(s=>s.name===state.skill)?.description||'';$('#skill-launch').textContent=`Launch with /${state.skill}`;$('#skill-content').textContent=state.skillDetail?.[state.part]||'No content available.';}
$('#skill-harness').onchange=loadSkillDetail;$('#skill-parts').onclick=e=>{const b=e.target.closest('[data-part]');if(b){state.part=b.dataset.part;renderSkill();}};
$('#workflow-form').onsubmit=action(async e=>{e.preventDefault();const data=fields(e.currentTarget);data.allow_standalone=e.currentTarget.elements.allow_standalone.checked;const result=await api('/api/workflows/launch','POST',data);notice(`Workflow ${result.state}: ${result.reason||result.address||''}`);await refreshFleet();if(result.address)openTerminal(result.address);});
$('#worker-form').onsubmit=action(async e=>{e.preventDefault();const result=await api('/api/workers/launch','POST',fields(e.currentTarget));notice(`Worker ${result.state}: ${result.reason||result.address||''}`);await refreshFleet();if(result.address)openTerminal(result.address);});
async function readArtifact(relative) { const result=await api(`/api/runs/artifact?path=${encodeURIComponent(relative)}`);$('#artifact-title').textContent=result.path;$('#artifact-content').textContent=result.content;switchView('skills');$('#reports').open=true; }
async function loadRuns() {try {const data=await api('/api/runs');const list=$('#runs-list'), inspector=$('#inspector-artifacts');list.replaceChildren();inspector.replaceChildren();for(const run of data.runs||[]) {const details=document.createElement('details');const summary=text('summary',run.run_id);details.append(summary);for(const file of run.files||[]) {const name=typeof file==='string'?file:(file.path||file.name);if(!name)continue;const relative=name.startsWith(`${run.run_id}/`)?name:`${run.run_id}/${name}`;const b=text('button',name);b.onclick=action(()=>readArtifact(relative));details.append(b);if(/(?:^|\/)(?:plan|scout_report|final_plan|review_report)\.md$/.test(name)){const link=text('button',`${run.run_id} / ${name}`);link.onclick=action(()=>readArtifact(relative));inspector.append(link);}}list.append(details);}if(!(data.runs||[]).length)list.append(text('p','No runs found.'));}catch(e){notice(e.message);}}
$('#runs-refresh').onclick=loadRuns;
function setupViews() {
  const grid=$('#settings-grid');
  function card(title,...nodes) {const article=document.createElement('article');article.className='card';article.append(text('h3',title),...nodes);grid.append(article);}
  card('AiHead Settings',$('#aihead-status'),$('#settings-form'));
  card('Models & Ratings',$('#models'));
  card('Squad Preview',$('#squad'));
  grid.append($('#capabilities').closest('article'));
  const advanced=$('#proposal-result').closest('details.advanced'); advanced.querySelector('summary').textContent='Advanced: Proposal & Route Validator';grid.append(advanced);
  const link=text('button','Open Saved Reports');link.type='button';link.onclick=()=>{switchView('skills');$('#reports').open=true;};advanced.append(link);
  const reports=document.createElement('details');reports.id='reports';reports.className='card wide';reports.append(text('summary','Saved Reports (.orchestration/)'));const old=$('#legacy-runs');reports.append($('#runs-refresh'),old.querySelector('.archive'));$('#view-skills .grid').append(reports);
  $('#workflow-form').closest('article').hidden=true;
}
function stream() {
  const connection=$('#connection'); let source=null, delay=1000, retry=null;
  function record(type, data) {
    if(!state.eventsPaused) { const li=text('li',`${type} ${typeof data==='string'?data:JSON.stringify(data)}`); $('#event-list').prepend(li); while($('#event-list').children.length>100) $('#event-list').lastElementChild.remove(); }
    refreshFleet().then(health).catch(()=>{});
  }
  function fallback() {
    if(source) return;
    source=new EventSource('/api/events');
    source.onopen=()=>{connection.textContent='LIVE';};
    source.onerror=()=>{connection.textContent='RECONNECTING';};
    for(const type of ['snapshot','core','resync']) source.addEventListener(type,event=>record(type,event.data));
  }
  function connect() {
    const scheme=location.protocol==='https:'?'wss:':'ws:'; let socket;
    try { socket=new WebSocket(`${scheme}//${location.host}/ws/events`); }
    catch { fallback(); retry=setTimeout(connect,delay); delay=Math.min(delay*2,30000); return; }
    let opened=false;
    const timeout=setTimeout(()=>{if(!opened) socket.close();},5000);
    socket.onopen=()=>{opened=true;clearTimeout(timeout);delay=1000;if(source){source.close();source=null;}connection.textContent='LIVE';};
    socket.onmessage=event=>{try {const data=JSON.parse(event.data);if(['snapshot','event','resync'].includes(data.type)) record(data.type,data);} catch { /* Ignore malformed frames. */ }};
    socket.onerror=()=>socket.close();
    socket.onclose=()=>{clearTimeout(timeout);connection.textContent='RECONNECTING';fallback();clearTimeout(retry);retry=setTimeout(connect,delay);delay=Math.min(delay*2,30000);};
  }
  connect();
}
$('#events-pause').onclick=e=>{state.eventsPaused=!state.eventsPaused;e.currentTarget.textContent=state.eventsPaused?'Resume':'Pause';};$('#events-clear').onclick=()=>$('#event-list').replaceChildren();
setupViews();populateHarnesses().catch(e=>notice(e.message));loadAihead();switchView(location.pathname==='/aihead'?'settings':'terminals');refreshFleet().then(health).catch(e=>notice(e.message));loadRuns();templates();stream();setInterval(()=>refreshFleet().then(health).catch(()=>{}),15000);
