import {TerminalPane} from './terminal.js';

const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const state = {terminals:[], selected:null, open:[], split:false, views:new Map(), eventsPaused:false, skill:'aihead', part:'body', skillDetail:null};
const addr = t => String(t.address ?? t.addr ?? t.id ?? '');
const label = t => t.name || addr(t);
const status = t => String(t.status?.kind || t.status || t.state || 'idle').toLowerCase();
const finished = t => ['done','finished','exited','dead','error','failed','stopped'].includes(status(t)) || t.finished === true;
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
function switchView(name) { $$('.view').forEach(el => {el.hidden=el.id!==`view-${name}`;}); $$('[data-view]').forEach(el=>{el.classList.toggle('active',el.dataset.view===name); if(el.dataset.view===name) el.setAttribute('aria-current','page'); else el.removeAttribute('aria-current');}); if(name==='aihead') loadAihead(); if(name==='skills') loadSkills(); if(name==='runs') loadRuns(); $('#fleet').classList.remove('open'); $('#fleet-toggle').setAttribute('aria-expanded','false'); }
$$('[data-view]').forEach(el=>el.addEventListener('click',()=>switchView(el.dataset.view)));
$('#fleet-toggle').addEventListener('click',()=>{ const open=$('#fleet').classList.toggle('open'); $('#fleet-toggle').setAttribute('aria-expanded',String(open)); });
document.addEventListener('keydown',e=>{ if(e.altKey && /^[1-4]$/.test(e.key)) { e.preventDefault(); switchView(['terminals','aihead','skills','runs'][+e.key-1]); } else if(e.key==='/' && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName) && !document.activeElement.classList.contains('terminal-screen')) { e.preventDefault(); $('#fleet').classList.add('open'); $('#fleet-search').focus(); } else if(e.key==='Escape') { $('#fleet').classList.remove('open'); $('#fleet-toggle').setAttribute('aria-expanded','false'); $$('.events[open]').forEach(d=>d.open=false); } });
$$('[data-close]').forEach(button=>button.addEventListener('click',()=>button.closest('dialog').close()));
function openDialog(selector) { $(selector).showModal(); }
$('#spawn-open').onclick=$('#spawn-main').onclick=()=>openDialog('#spawn-dialog');

function renderFleet() {
  const container=$('#fleet-list'); container.replaceChildren(); const query=$('#fleet-search').value.toLowerCase();
  const matching=state.terminals.filter(t=>JSON.stringify([label(t),addr(t),t.cwd,t.status,t.labels]).toLowerCase().includes(query));
  const visible=matching.filter(t=>$('#show-finished').checked || !finished(t));
  const allAddresses=new Set(visible.map(addr)); const parents=new Set(visible.map(t=>String(t.parent?.address || t.parent || '')).filter(Boolean));
  const groups=[['AiHead Directors',[]],['Inspectors & Plans',[]],['Active Trees',[]],['Other Live',[]],['Finished',[]]];
  for(const t of visible) { const l=t.labels||{}; const parent=String(t.parent?.address || t.parent || ''); const index=finished(t)?4:l['aihead.role']==='head'?0:(l['herdr.role']==='inspector'||l['aihead.view'])?1:(allAddresses.has(parent)||parents.has(addr(t)))?2:3; groups[index][1].push(t); }
  for(const [name,items] of groups) { const section=document.createElement(name==='Finished'?'details':'section'); if(name==='Finished') section.open=true; const title=text(name==='Finished'?'summary':'div',`${name.toUpperCase()}  ${items.length}`,'group-title'); section.append(title);
    const ordered=[]; const remaining=[...items]; if(name==='Active Trees') { const ids=new Set(items.map(addr)); const visit=(t,depth,seen)=>{ if(seen.has(addr(t))) return; seen.add(addr(t)); ordered.push([t,depth]); for(const c of items) if(String(c.parent?.address||c.parent||'')===addr(t)) visit(c,depth+1,seen); }; const seen=new Set(); for(const t of items) if(!ids.has(String(t.parent?.address||t.parent||''))) visit(t,0,seen); for(const t of items) visit(t,0,seen); } else remaining.forEach(t=>ordered.push([t,0]));
    for(const [t,depth] of ordered) { const button=document.createElement('button'); button.className=`fleet-row${addr(t)===state.selected?' selected':''}`; button.style.paddingLeft=`${.55+Math.min(depth,5)*.8}rem`; const title=text('strong',label(t)); const detail=document.createElement('small'); const pill=text('span',status(t),`status ${status(t).replace(/[^a-z]/g,'')}`); detail.append(pill, document.createTextNode([t.labels?.['status.kind'],t.labels?.['status.msg'],t.turn!=null?`turn ${t.turn}`:'',t.cwd||addr(t)].filter(Boolean).join(' · '))); button.append(title,detail); button.onclick=()=>openTerminal(addr(t)); section.append(button); }
    container.append(section);
  }
  $('#fleet-count').textContent=state.terminals.length; const select=$('#worker-parent'); const current=select.value; select.replaceChildren(new Option('Select terminal','')); for(const t of state.terminals.filter(t=>!finished(t))) select.add(new Option(`${label(t)} (${addr(t)})`,addr(t))); select.value=current;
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
  for(const address of shown) { let view=state.views.get(address); if(!view) { const pane=document.createElement('section'); pane.className='terminal-pane'; pane.setAttribute('role','tabpanel'); const head=document.createElement('div'); head.className='terminal-head'; const mode=text('span','CONNECTING'); head.append(text('span',address),mode); pane.append(head); view=new TerminalPane(pane,address,m=>{mode.textContent=m==='pty'?'PTY LIVE':'SNAPSHOT FALLBACK';}); view.pane=pane; state.views.set(address,view); } panes.append(view.pane); }
  $('#terminal-controls').hidden=!state.selected; $('#layout-toggle').textContent=state.split?'Focus view':'Split view'; const t=state.terminals.find(x=>addr(x)===state.selected); $('#remove').disabled=!t||!finished(t); $('#keep').textContent=t?.keep?'Unkeep':'Keep';
}
$('#layout-toggle').onclick=()=>{state.split=!state.split;renderTerminals();};
async function terminalAction(endpoint,body={}) { if(!state.selected) return; await api(`${path(state.selected)}/${endpoint}`,'POST',body); notice(`${endpoint} sent to ${state.selected}`); await refreshFleet(); }
$('#send-form').onsubmit=action(async e=>{e.preventDefault();await terminalAction('send',{text:$('#send-text').value,force:$('#send-force').checked});$('#send-text').value='';});
$('#quick-keys').onclick=action(async e=>{const b=e.target.closest('[data-keys]');if(b) await terminalAction('keys',{keys:b.dataset.keys.split(',')});});
$('#interrupt').onclick=action(()=>terminalAction('interrupt'));
$('#keep').onclick=action(()=>{const t=state.terminals.find(x=>addr(x)===state.selected); return terminalAction('keep',{keep:!t?.keep});});
$('#labels').onclick=()=>{const t=state.terminals.find(x=>addr(x)===state.selected);$('#labels-input').value=pretty(t?.labels||{});openDialog('#labels-dialog');};
$('#labels-form').onsubmit=action(async e=>{e.preventDefault();await terminalAction('label',{labels:JSON.parse($('#labels-input').value)});$('#labels-dialog').close();});
$('#kill').onclick=()=>openDialog('#kill-dialog'); $('#kill-confirm').onclick=action(async()=>{await terminalAction('kill');$('#kill-dialog').close();});
$('#remove').onclick=action(async()=>{const address=state.selected;await api(path(address),'DELETE');state.open=state.open.filter(a=>a!==address);state.selected=state.open.at(-1)||null;await refreshFleet();renderTerminals();});
$('#spawn-form').onsubmit=action(async e=>{e.preventDefault();const data=fields(e.currentTarget);data.argv=(data.argv||'').split('\n').map(s=>s.trim()).filter(Boolean);data.keep=e.currentTarget.elements.keep.checked;delete data.template;const result=await api('/api/terminals','POST',data);$('#spawn-dialog').close();await refreshFleet();openTerminal(result.address||result.terminal?.address);});
async function templates() { try {const data=await api('/api/templates');const entries=data.templates||[];for(const t of Array.isArray(entries)?entries:Object.values(entries)) {const name=typeof t==='string'?t:t.name;if(!name)continue;const option=new Option(name,name);option.dataset.argv=JSON.stringify(t.argv||[]);$('#spawn-form').elements.template.add(option);}} catch {} }
$('#spawn-form').elements.template.onchange=e=>{try {const argv=JSON.parse(e.target.selectedOptions[0].dataset.argv||'[]');if(argv.length) e.target.form.elements.argv.value=argv.join('\n');} catch {}};

async function loadAihead() { try {const data=await api('/api/aihead');$('#aihead-status').textContent=pretty({running:data.running,terminal:data.terminal,binding:data.binding,autonomy:data.autonomy});$('#models').textContent=pretty({available_models:data.available_models,unrated_models:data.unrated_models,ratings_count:data.ratings_count});$('#settings-form').elements.automode.checked=!!data.automode;$('#settings-form').elements.routing_profile.value=data.routing_profile||'balanced'; const list=$('#inspectors');list.replaceChildren();for(const t of data.inspectors||[]) {const b=text('button',label(t));b.onclick=()=>{ $('#reply-target').value=t.parent?.address||t.parent||addr(t);openTerminal(addr(t));};list.append(b);} if(!(data.inspectors||[]).length) list.append(text('p','No active inspectors.')); } catch(e){notice(e.message);} }
$('#ensure-form').onsubmit=action(async e=>{e.preventDefault();const data=fields(e.currentTarget);data.automode=e.currentTarget.elements.automode.checked;const result=await api('/api/aihead/ensure','POST',data);notice(`Director: ${result.state || 'ready'} (${result.address || 'unknown address'})`);await refreshFleet();await loadAihead();});
$('#objective-form').onsubmit=action(async e=>{e.preventDefault();await api('/api/aihead/send','POST',{text:$('#objective').value,force:$('#objective-force').checked});$('#objective').value='';notice('Directive sent.');});
$('#settings-form').onsubmit=action(async e=>{e.preventDefault();await api('/api/aihead/settings','PATCH',{automode:e.currentTarget.elements.automode.checked,routing_profile:e.currentTarget.elements.routing_profile.value});notice('Settings saved.');await loadAihead();});
for(const [id,url] of [['proposal-submit','/api/proposal'],['route-submit','/api/route/validate']]) $(`#${id}`).onclick=action(async()=>{$('#proposal-result').textContent=pretty(await api(url,'POST',JSON.parse($('#proposal-input').value)));});
$('#reply-form').onsubmit=action(async e=>{e.preventDefault();await api(`${path($('#reply-target').value)}/send`,'POST',{text:$('#reply-text').value,force:false});$('#reply-text').value='';notice('Reply sent.');});

async function loadSkills() { try {const [skills,catalog,squad]=await Promise.all([api('/api/skills'),api('/api/catalog'),api('/api/squad?mode=core')]);const buttons=$('#skill-buttons');buttons.replaceChildren();for(const item of skills.skills||[]) {const name=typeof item==='string'?item:item.name;const b=text('button',`/${name}`);b.onclick=()=>{state.skill=name;loadSkillDetail();};buttons.append(b);} const harnesses=catalog.core_capabilities?.harnesses||{}; const tbody=$('#capabilities');tbody.replaceChildren();const select=$('#skill-harness');const previous=select.value;select.replaceChildren(new Option('None',''));for(const [name,cap] of Object.entries(harnesses)) {select.add(new Option(name,name));const row=document.createElement('tr');for(const v of [name,cap.head_supported,cap.worker_supported,cap.prompt_delivery,cap.prompt_visibility,cap.route_verified])row.append(text('td',v??'—'));tbody.append(row);}select.value=previous;$('#squad').textContent=pretty(squad);await loadSkillDetail();}catch(e){notice(e.message);} }
async function loadSkillDetail() {try {const harness=$('#skill-harness').value;state.skillDetail=await api(`/api/skills/${encodeURIComponent(state.skill)}${harness?`?harness=${encodeURIComponent(harness)}`:''}`);renderSkill();}catch(e){notice(e.message);}}
function renderSkill() {$('#skill-content').textContent=state.skillDetail?.[state.part]||'No content available.';}
$('#skill-harness').onchange=loadSkillDetail;$('#skill-parts').onclick=e=>{const b=e.target.closest('[data-part]');if(b){state.part=b.dataset.part;renderSkill();}};
$('#workflow-form').onsubmit=action(async e=>{e.preventDefault();const data=fields(e.currentTarget);data.allow_standalone=e.currentTarget.elements.allow_standalone.checked;const result=await api('/api/workflows/launch','POST',data);notice(`Workflow ${result.state}: ${result.reason||result.address||''}`);await refreshFleet();if(result.address)openTerminal(result.address);});
$('#worker-form').onsubmit=action(async e=>{e.preventDefault();const result=await api('/api/workers/launch','POST',fields(e.currentTarget));notice(`Worker ${result.state}: ${result.reason||result.address||''}`);await refreshFleet();if(result.address)openTerminal(result.address);});
async function readArtifact(relative) { const result=await api(`/api/runs/artifact?path=${encodeURIComponent(relative)}`);$('#artifact-title').textContent=result.path;$('#artifact-content').textContent=result.content;switchView('runs'); }
async function loadRuns() {try {const data=await api('/api/runs');const list=$('#runs-list'), inspector=$('#inspector-artifacts');list.replaceChildren();inspector.replaceChildren();for(const run of data.runs||[]) {const details=document.createElement('details');const summary=text('summary',run.run_id);details.append(summary);for(const file of run.files||[]) {const name=typeof file==='string'?file:(file.path||file.name);if(!name)continue;const relative=name.startsWith(`${run.run_id}/`)?name:`${run.run_id}/${name}`;const b=text('button',name);b.onclick=action(()=>readArtifact(relative));details.append(b);if(/(?:^|\/)(?:plan|scout_report|final_plan|review_report)\.md$/.test(name)){const link=text('button',`${run.run_id} / ${name}`);link.onclick=action(()=>readArtifact(relative));inspector.append(link);}}list.append(details);}if(!(data.runs||[]).length)list.append(text('p','No runs found.'));}catch(e){notice(e.message);}}
$('#runs-refresh').onclick=loadRuns;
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
switchView(location.pathname==='/aihead'?'aihead':'terminals');refreshFleet().then(health).catch(e=>notice(e.message));loadRuns();templates();stream();setInterval(()=>refreshFleet().then(health).catch(()=>{}),15000);
