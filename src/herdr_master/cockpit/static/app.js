import {TerminalPane, applyCtrlModifier, clampTerminalFontSize, loadTerminalFontSize, saveTerminalFontSize, terminalFontSize, pathBasename, withQueryParams} from './terminal.js?v=29';
import {createSettingsController} from './settings.js';
import {createSTTController} from './stt.js?v=20';

const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const tr = (key, fallback) => (globalThis.CockpitI18n ? globalThis.CockpitI18n.t(key, fallback) : (fallback ?? key));
const trStatus = (raw, fallback) => (globalThis.CockpitI18n ? globalThis.CockpitI18n.tStatus(raw, fallback) : (fallback ?? raw));
const state = {terminals:[], selected:null, open:[], openedFinished:new Set(), split:false, panes:{left:[], right:[]}, active:{left:null, right:null}, activePane:'left', views:new Map(), eventsPaused:false, skill:'aihead', part:'body', skillDetail:null, skills:[], experts:[], models:{}, aihead:null, conn:'', machine:'', connections:[], machines:[], connStatus:'connecting', connError:''};
let connectionGeneration = 0;
const addr = t => String(t.address ?? t.addr ?? t.id ?? '');
const label = t => {
  const custom=String(t.labels?.['aihead.name'] || '').trim(); if(custom) return custom;
  const name=String(t.name || '').trim(); if(name) return name;
  const folder=pathBasename(t.cwd);
  const agent=t.agent || t.foreground?.name || t.title || t.where;
  return [folder,agent].filter(Boolean).join(' · ') || addr(t);
};
const HARNESS_ICONS = {
  agy: '<svg viewBox="0 0 16 16" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" d="M8 2.2 13.2 12.8 8 10.2 2.8 12.8Z"/><circle cx="8" cy="7.2" r="1.2" fill="currentColor"/></svg>',
  pi: '<svg viewBox="0 0 16 16" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" d="M2.5 5h11M5.6 5v7.5c0 .7-.4 1.2-1 1.2M10.4 5v6.4c0 1.3.7 2 1.8 2"/></svg>',
  claude: '<svg viewBox="0 0 16 16" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" d="M8 2v12M2 8h12M3.8 3.8l8.4 8.4M12.2 3.8l-8.4 8.4"/></svg>',
  codex: '<svg viewBox="0 0 16 16" aria-hidden="true"><polygon fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" points="8,1.8 13.4,4.9 13.4,11.1 8,14.2 2.6,11.1 2.6,4.9"/><circle cx="8" cy="8" r="2.2" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>',
  gemini: '<svg viewBox="0 0 16 16" aria-hidden="true"><path fill="currentColor" d="M8 1.5c.6 3.5 3 5.9 6.5 6.5-3.5.6-5.9 3-6.5 6.5-.6-3.5-3-5.9-6.5-6.5 3.5-.6 5.9-3 6.5-6.5Z"/></svg>',
  opencode: '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="2" y="2.5" width="12" height="11" rx="2.2" fill="none" stroke="currentColor" stroke-width="1.5"/><path fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" d="M5 6.5 7.2 8.2 5 10M8.5 10H11"/></svg>',
  hermes: '<svg viewBox="0 0 16 16" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" d="M2.2 9.5C4.5 5 8.5 3 13.8 3c-1.4 3.4-3.7 5.5-7 6.5M5.5 10.5c2 .2 4.6-.3 6.8-2.2-.9 2.6-3 4.3-6.3 4.7"/></svg>',
  kilo: '<svg viewBox="0 0 16 16" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" d="M4.2 2.8v10.4M11.8 2.8 5.4 8l6.6 5.2"/></svg>',
  shell: '<svg viewBox="0 0 16 16" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" d="M3 4.5 7 8 3 11.5M8.5 11.5H13"/></svg>',
};
const HARNESS_NAMES = {agy:'Antigravity', pi:'Pi', claude:'Claude', codex:'Codex', gemini:'Gemini', opencode:'OpenCode', hermes:'Hermes', kilo:'Kilo', shell:'Shell'};
function normalizeHarness(raw) {
  const s = String(raw || '').trim().toLowerCase().replace(/^.*[\\/]/, '').replace(/\.(?:exe|cmd|bat|ps1)$/i, '');
  if (!s) return '';
  if (s === 'agy' || s.includes('antigravity')) return 'agy';
  if (s === 'pi') return 'pi';
  if (s === 'claude' || s.startsWith('claude-')) return 'claude';
  if (s === 'codex' || s.startsWith('codex-')) return 'codex';
  if (s === 'gemini' || s.startsWith('gemini-')) return 'gemini';
  if (s === 'opencode' || s.startsWith('opencode-')) return 'opencode';
  if (s === 'hermes' || s.startsWith('hermes-')) return 'hermes';
  if (s === 'kilo' || s.startsWith('kilo')) return 'kilo';
  return '';
}
function harnessOf(t) {
  const candidates = [
    t.labels?.['herdr.kind'], t.labels?.['aihead.harness'], t.labels?.['harness'],
    t.status?.app, t.agent, t.foreground?.name,
    Array.isArray(t.foreground?.argv) ? t.foreground.argv[0] : '',
    Array.isArray(t.argv) ? t.argv[0] : '',
  ];
  for (const c of candidates) { const k = normalizeHarness(c); if (k) return k; }
  return 'shell';
}
function harnessIcon(kind) {
  const k = HARNESS_ICONS[kind] ? kind : 'shell';
  const span = document.createElement('span');
  span.className = `harness-icon harness-${k}`;
  span.title = HARNESS_NAMES[k] || k;
  span.innerHTML = HARNESS_ICONS[k];
  return span;
}
function parseArgvModelEffort(argv) {
  let model = '', effort = '';
  if (!Array.isArray(argv)) return {model, effort};
  for (let i = 0; i < argv.length; i++) {
    const a = String(argv[i] || '');
    if (a === '--') break;
    if ((a === '--model' || a === '-m') && argv[i + 1]) { model = String(argv[++i]); }
    else if (a.startsWith('--model=')) { model = a.slice(8); }
    else if ((a === '--effort' || a === '--thinking' || a === '--reasoning-effort' || a === '--variant') && argv[i + 1]) { effort = String(argv[++i]); }
    else if (a.startsWith('--effort=')) { effort = a.slice(9); }
    else if (a.startsWith('--thinking=')) { effort = a.slice(11); }
    else if (a.startsWith('--reasoning-effort=')) { effort = a.slice(19); }
    else if (a.startsWith('--variant=')) { effort = a.slice(10); }
    else if (a === '-c' && typeof argv[i + 1] === 'string' && argv[i + 1].startsWith('model_reasoning_effort=')) {
      effort = argv[++i].split('=', 2)[1].replace(/^["']|["']$/g, '');
    }
  }
  return {model, effort};
}
function modelEffortOf(t) {
  let model = String(t.labels?.['aihead.model'] || t.labels?.['herdr.model'] || t.labels?.['model'] || '').trim();
  let effort = String(t.labels?.['aihead.effort'] || t.labels?.['herdr.effort'] || t.labels?.['effort'] || '').trim();
  for (const argv of [t.foreground?.argv, t.argv]) {
    if (model && effort) break;
    const parsed = parseArgvModelEffort(argv);
    if (!model && parsed.model) model = parsed.model;
    if (!effort && parsed.effort) effort = parsed.effort;
  }
  if (model && effort) return `${model}/${effort}`;
  return model || effort || '';
}
const status = t => String(t.status?.state || (typeof t.status === 'string' ? t.status : null) || t.state || 'idle').toLowerCase();
const finished = t => t.state === 'finished' || t.finished === true || t.exit_code != null;
const text = (tag, value, className) => { const el=document.createElement(tag); el.textContent=String(value ?? ''); if(className) el.className=className; return el; };
const path = address => `/api/terminals/${encodeURIComponent(address)}`;
let noticeTimer = null;
function notice(message) {
  const el = $('#notice');
  el.textContent = message;
  clearTimeout(noticeTimer);
  if (message) noticeTimer = setTimeout(() => { el.textContent = ''; noticeTimer = null; }, 3500);
}
const apiTimeoutMs = 30000;
// Inbox replies block on the source terminal's turn start (server RPC allows up to 75s).
const inboxReplyTimeoutMs = 80000;
// force: only the follow-up form on already-answered items opts in; the server skips redelivery to non-pending items otherwise.
const inboxReply = (item, text, force=false) => api(`/api/inbox/${encodeURIComponent(item.id)}/reply`,'POST',force?{text,force:true}:{text},{timeoutMs:inboxReplyTimeoutMs});
const MACHINE_GET_PATHS = new Set([
  '/api/host/capabilities',
  '/api/host/harnesses',
  '/api/folders',
  '/api/folders/browse',
  '/api/inbox',
  '/api/plans',
  '/api/reminders',
  '/api/agent-chat',
  '/api/experts',
  '/api/experts/export',
  '/api/tasks',
]);
const MACHINE_POST_PATHS = new Set([
  '/api/host/skills/install',
  '/api/terminals',
  '/api/agents/launch',
  '/api/aihead/ensure',
  '/api/workflows/launch',
  '/api/workers/launch',
  '/api/inbox',
  '/api/inbox/clear-non-pending',
  '/api/plans',
  '/api/plans/clear-non-pending',
  '/api/reminders/sync',
  '/api/experts',
  '/api/experts/import',
  '/api/tasks',
]);
const MACHINE_PUT_PATHS = new Set([]);
const MACHINE_DELETE_PATHS = new Set([]);
function isMachineGetPath(pathname) {
  if (MACHINE_GET_PATHS.has(pathname)) return true;
  if (/^\/api\/plans\/[^/]+$/.test(pathname)) return true;
  if (/^\/api\/reminders(?:\/sync)?$/.test(pathname)) return true;
  if (/^\/api\/experts\/[^/]+$/.test(pathname)) return true;
  return false;
}
function isMachinePostPath(pathname) {
  if (MACHINE_POST_PATHS.has(pathname)) return true;
  if (/^\/api\/inbox\/[^/]+\/(?:reply|dismiss)$/.test(pathname)) return true;
  if (/^\/api\/plans\/[^/]+\/decide$/.test(pathname)) return true;
  if (/^\/api\/reminders(?:\/sync)?$/.test(pathname)) return true;
  if (/^\/api\/reminders\/[^/]+\/dismiss$/.test(pathname)) return true;
  if (/^\/api\/experts\/[^/]+\/launch$/.test(pathname)) return true;
  return /^\/api\/host\/harnesses\/[^/]+\/(?:install|update)$/.test(pathname);
}
function isMachinePutPath(pathname) {
  if (MACHINE_PUT_PATHS.has(pathname)) return true;
  return /^\/api\/experts\/[^/]+$/.test(pathname);
}
function isMachineDeletePath(pathname) {
  if (MACHINE_DELETE_PATHS.has(pathname)) return true;
  if (/^\/api\/inbox\/[^/]+$/.test(pathname)) return true;
  if (/^\/api\/plans\/[^/]+$/.test(pathname)) return true;
  if (/^\/api\/tasks\/[^/]+$/.test(pathname)) return true;
  return /^\/api\/experts\/[^/]+$/.test(pathname);
}
function isExpertLaunchPath(pathname) {
  return /^\/api\/experts\/[^/]+\/launch$/.test(pathname);
}
function decorateApiRequest(url, method, body) {
  const raw = String(url);
  const qIdx = raw.indexOf('?');
  const pathname = qIdx === -1 ? raw : raw.slice(0, qIdx);
  const upperMethod = String(method || 'GET').toUpperCase();
  const conn = typeof state !== 'undefined' ? String(state.conn || '').trim() : '';
  const machine = typeof state !== 'undefined' ? String(state.machine || '').trim() : '';
  const skipConn = pathname === '/api/connections' || pathname.startsWith('/api/connections/') || pathname.startsWith('/api/auth/');
  let nextUrl = raw;
  const paramsToAdd = [];
  if (conn && !skipConn) paramsToAdd.push(['conn', conn]);
  if (machine && (
    (upperMethod === 'GET' && isMachineGetPath(pathname))
    || (upperMethod === 'PUT' && isMachinePutPath(pathname))
    || (upperMethod === 'DELETE' && isMachineDeletePath(pathname))
    || (upperMethod === 'POST' && isExpertLaunchPath(pathname))
  )) {
    paramsToAdd.push(['on', machine]);
  }
  if (paramsToAdd.length) {
    const search = new URLSearchParams(qIdx === -1 ? '' : raw.slice(qIdx + 1));
    for (const [k, v] of paramsToAdd) {
      if (!search.has(k)) search.set(k, v);
    }
    const qs = search.toString();
    nextUrl = qs ? `${pathname}?${qs}` : pathname;
  }
  let nextBody = body;
  if (machine && upperMethod === 'POST' && isMachinePostPath(pathname)) {
    if (nextBody && typeof nextBody === 'object' && !Array.isArray(nextBody)) {
      if (!('on' in nextBody) || nextBody.on == null || nextBody.on === '') {
        nextBody = {...nextBody, on: machine};
      }
    } else if (nextBody === undefined) {
      nextBody = {on: machine};
    }
  }
  return {url: nextUrl, body: nextBody};
}
async function api(url, method='GET', body, {timeoutMs=apiTimeoutMs}={}) {
  const req = decorateApiRequest(url, method, body);
  const options={method, headers:{}, signal: AbortSignal.timeout(timeoutMs)};
  if(req.body !== undefined) { options.headers['Content-Type']='application/json'; options.body=JSON.stringify(req.body); }
  const response=await fetch(req.url,options); let result; try { result=await response.json(); } catch { result={}; }
  if(!response.ok) { const msg = typeof result.error === 'string' ? result.error : (result.error?.message || `${response.status} ${response.statusText}`); const err=new Error(msg); err.status=response.status; err.code=result.code || result.error?.code; err.field=result.field || result.error?.field; err.field_errors=result.field_errors || result.error?.field_errors; throw err; } return result;
}
function action(fn) { return async event => { try { await fn(event); } catch(error) { notice(error.message); } }; }
$('#attach-file').addEventListener('click', () => $('#attachment-input').click());
$('#attachment-input').addEventListener('change', event => { const file=event.target.files[0]; const view=state.views.get(state.selected); if (file && view) view.attach(file); event.target.value=''; });
function fields(form) { const result={}; for(const [key,value] of new FormData(form)) if(value !== '') result[key]=value; return result; }
function pretty(value) { return JSON.stringify(value, null, 2); }
function switchView(name, opts = {}) { if(name!=='agent-chat') agentChatSTTController.cancel(); else sttController.cancel(); $$('.view').forEach(el => {el.hidden=el.id!==`view-${name}`;}); $$('[data-view]').forEach(el=>{const isActive=el.dataset.view===name; el.classList.toggle('active',isActive); if(el.getAttribute('role')==='tab'){el.setAttribute('aria-selected',String(isActive)); el.tabIndex=isActive?0:-1;} else if(isActive){el.setAttribute('aria-current','page');} else {el.removeAttribute('aria-current');}}); $('#fleet-settings-toggle')?.classList.toggle('has-active',['skills','experts','settings','system','persona','vault','memory','help'].includes(name)); closeFleetSettings(); if(name==='help') loadHelpDocsView().catch(e=>notice(e.message)); if(name==='vault') loadVaultView().catch(e=>showVaultError(e.message)); if(name==='memory') loadMemoryView().catch(e=>showMemoryError(e.message)); if(name==='persona' && !personaLoaded) loadPersona().catch(e=>notice(e.message)); if(name==='experts') loadExpertsView().catch(e=>notice(e.message)); if(name==='inbox') {refreshInbox().catch(e=>notice(e.message));refreshReminders().catch(e=>notice(e.message));} if(name==='agent-chat') {markAgentChatRead();const list=$('#agent-chat-list');list.scrollTop=list.scrollHeight;refreshAgentChat().catch(e=>notice(e.message));} if(name==='plans') refreshPlans().catch(e=>notice(e.message)); if(name==='crons') refreshCrons().catch(e=>notice(e.message)); if(name==='tasks') refreshTasks().catch(e=>notice(e.message)); if(name==='terminals') {requestAnimationFrame(()=>state.views.forEach(view=>view.resize()));refreshTerminalSkillWarning();} if(name==='settings') {settingsController.load().then(()=>renderSystemVoice()).catch(e=>notice(e.message));} if(name==='system') {if(opts.subtab) setSystemTab(opts.subtab); ensureSystemTabLoaded(systemState.activeTab).catch(e=>notice(e.message));} if(name==='skills') {loadSkills();loadRuns();} closeMobileFleet(); }
$$('[data-view]').forEach(el=>el.addEventListener('click',()=>switchView(el.dataset.view)));
const fleetMedia=matchMedia('(max-width: 959px)');
const shell=$('.shell'), fleet=$('#fleet'), resizer=$('#fleet-resizer');
let fleetWidth=290, resizeFrame=0;
try {const saved=Number(localStorage.getItem('cockpit.fleetWidth'));if(saved) fleetWidth=Math.min(560,Math.max(200,saved));shell.classList.toggle('fleet-collapsed',localStorage.getItem('cockpit.fleetCollapsed')==='true');} catch { /* Storage may be unavailable. */ }
function saveFleet(key,value) {try {localStorage.setItem(key,String(value));} catch { /* Sidebar remains usable without storage. */ }}
function fitTerminals() {if(resizeFrame)cancelAnimationFrame(resizeFrame);resizeFrame=requestAnimationFrame(()=>{resizeFrame=0;state.views.forEach(view=>view.resize());});}
function syncFleet() {const expanded=fleetMedia.matches?fleet.classList.contains('open'):!shell.classList.contains('fleet-collapsed');$('#fleet-toggle').setAttribute('aria-expanded',String(expanded));resizer.tabIndex=!fleetMedia.matches&&expanded?0:-1;}
function closeMobileFleet() {if(fleetMedia.matches) {fleet.classList.remove('open');syncFleet();}}
function setFleetWidth(width) {fleetWidth=Math.round(Math.max(200,Math.min(560,width)));shell.style.setProperty('--fleet-width',`${fleetWidth}px`);resizer.setAttribute('aria-valuenow',String(fleetWidth));saveFleet('cockpit.fleetWidth',fleetWidth);fitTerminals();}
function toggleFleet() {if(fleetMedia.matches) fleet.classList.toggle('open');else {shell.classList.toggle('fleet-collapsed');saveFleet('cockpit.fleetCollapsed',shell.classList.contains('fleet-collapsed'));}syncFleet();fitTerminals();}
$('#fleet-toggle').addEventListener('click',toggleFleet);$('#fleet-collapse').addEventListener('click',toggleFleet);
fleetMedia.addEventListener('change',()=>{fleet.classList.remove('open');syncFleet();fitTerminals();});
resizer.addEventListener('pointerdown',e=>{if(e.button!==0)return;e.preventDefault();resizer.setPointerCapture(e.pointerId);});
resizer.addEventListener('pointermove',e=>{if(resizer.hasPointerCapture(e.pointerId))setFleetWidth(e.clientX-shell.getBoundingClientRect().left);});
resizer.addEventListener('pointerup',e=>{if(resizer.hasPointerCapture(e.pointerId))resizer.releasePointerCapture(e.pointerId);});
resizer.addEventListener('keydown',e=>{if(e.key==='ArrowLeft'||e.key==='ArrowRight') {e.preventDefault();setFleetWidth(fleetWidth+(e.key==='ArrowRight'?20:-20));}});
setFleetWidth(fleetWidth);syncFleet();
document.addEventListener('keydown',e=>{ if(e.altKey && /^[1-8]$/.test(e.key)) { e.preventDefault(); switchView(['terminals','inbox','plans','skills','settings','persona','system','experts'][+e.key-1]); } else if(e.altKey && !e.ctrlKey && !e.metaKey && e.key.toLowerCase()==='m' && (!$('#view-terminals').hidden || !$('#view-agent-chat').hidden)) { e.preventDefault(); if(!$('#view-agent-chat').hidden) agentChatSTTController.toggle(); else if(state.selected) sttController.toggle(); } else if(e.key==='/' && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName) && !document.activeElement.classList.contains('terminal-screen')) { e.preventDefault(); if(fleetMedia.matches) {fleet.classList.add('open');syncFleet();} else if(shell.classList.contains('fleet-collapsed')) toggleFleet(); $('#fleet-search').focus(); } else if(e.key==='Escape') { if(agentChatSTTController.isActive()) { e.preventDefault(); agentChatSTTController.cancel(); return; } if(sttController.isActive()) { e.preventDefault(); sttController.cancel(); return; } closeMobileFleet(); closeFleetSettings({restoreFocus: Boolean(fleetSettingsWrap?.contains(document.activeElement))}); $$('.events[open]').forEach(d=>d.open=false); } });
const fleetSettingsWrap=$('.fleet-settings-wrap'), fleetSettingsToggle=$('#fleet-settings-toggle'), fleetSettingsMenu=$('#fleet-settings-menu');
function fleetSettingsItems() {
  return fleetSettingsMenu ? [...fleetSettingsMenu.querySelectorAll('[role="menuitem"]:not(:disabled)')] : [];
}
function closeFleetSettings({restoreFocus = false} = {}) {
  if(!fleetSettingsWrap || !fleetSettingsToggle) return;
  const wasOpen = fleetSettingsWrap.classList.contains('open');
  fleetSettingsWrap.classList.remove('open');
  fleetSettingsToggle.setAttribute('aria-expanded','false');
  if (restoreFocus && wasOpen) fleetSettingsToggle.focus();
}
function openFleetSettings(focusTarget = null) {
  if(!fleetSettingsWrap || !fleetSettingsToggle) return;
  fleetSettingsWrap.classList.add('open');
  fleetSettingsToggle.setAttribute('aria-expanded','true');
  const items = fleetSettingsItems();
  if (focusTarget === 'first') items[0]?.focus();
  else if (focusTarget === 'last') items.at(-1)?.focus();
}
if(fleetSettingsWrap && fleetSettingsToggle && fleetSettingsMenu) {
  fleetSettingsToggle.addEventListener('click',e=>{
    e.stopPropagation();
    if (fleetSettingsWrap.classList.contains('open')) closeFleetSettings();
    else openFleetSettings();
  });
  fleetSettingsToggle.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      openFleetSettings(e.key === 'ArrowUp' ? 'last' : 'first');
    }
  });
  fleetSettingsMenu.addEventListener('keydown', e => {
    const items = fleetSettingsItems();
    if (!items.length) return;
    const idx = items.indexOf(document.activeElement);
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      items[(idx + 1 + items.length) % items.length]?.focus();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      items[(idx - 1 + items.length) % items.length]?.focus();
    } else if (e.key === 'Home') {
      e.preventDefault();
      items[0]?.focus();
    } else if (e.key === 'End') {
      e.preventDefault();
      items.at(-1)?.focus();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      closeFleetSettings({restoreFocus: true});
    }
  });
  document.addEventListener('click',e=>{ if(fleetSettingsWrap.classList.contains('open') && !fleetSettingsWrap.contains(e.target)) closeFleetSettings(); });
}
let fontSize = loadTerminalFontSize();
const decreaseFont = $('#terminal-font-decrease'), increaseFont = $('#terminal-font-increase');
function updateFontControls() {
  decreaseFont.setAttribute('aria-disabled', String(fontSize <= terminalFontSize.min));
  increaseFont.setAttribute('aria-disabled', String(fontSize >= terminalFontSize.max));
}
function changeTerminalFontSize(delta) {
  const next = clampTerminalFontSize(fontSize + delta);
  if (next === fontSize) return;
  fontSize = next;
  saveTerminalFontSize(fontSize);
  for (const view of state.views.values()) view.setFontSize(fontSize);
  updateFontControls();
}
decreaseFont.addEventListener('click', () => changeTerminalFontSize(-1));
increaseFont.addEventListener('click', () => changeTerminalFontSize(1));
updateFontControls();

const terminalHelpToggle=$('#terminal-help-toggle'), terminalHelpPanel=$('#terminal-help-panel');
if(terminalHelpToggle && terminalHelpPanel) terminalHelpToggle.addEventListener('click',()=>{ const expanded=terminalHelpPanel.hidden; terminalHelpPanel.hidden=!expanded; terminalHelpToggle.setAttribute('aria-expanded',String(expanded)); fitTerminals(); });
const fleetHelpToggle=$('#fleet-help-toggle'), fleetHelpPanel=$('#fleet-help-panel');
if(fleetHelpToggle && fleetHelpPanel) fleetHelpToggle.addEventListener('click',()=>{ const expanded=fleetHelpPanel.hidden; fleetHelpPanel.hidden=!expanded; fleetHelpToggle.setAttribute('aria-expanded',String(expanded)); });
$$('[data-close]').forEach(button=>button.addEventListener('click',()=>button.closest('dialog').close()));
function openDialog(selector) { $(selector).showModal(); }
let spawnNameManual = false;
function suggestSessionName() {
  const form=$('#spawn-form');
  if (spawnNameManual) return;
  const {terminal_type, skill, cwd, name, expert}=form.elements;
  const prefix=terminal_type.value==='expert'
    ? (expert?.value || 'expert')
    : (terminal_type.value==='agent' ? skill.value || 'agent' : 'shell');
  name.value=launcherSessionName(prefix, cwd.value);
}
function launcherSessionName(prefix, cwd) {
  const folder=pathBasename(cwd);
  return folder ? `${prefix}-${folder}` : prefix;
}
async function openLauncher({skill='', command=false, expertId=''}={}) {
  const form=$('#spawn-form');
  const type=form.elements.terminal_type;
  form.reset();
  spawnNameManual=false;
  spawnActiveTab='launch';
  runConfigState=null;
  type.value=expertId ? 'expert' : (skill ? 'agent' : '');
  type.disabled=command;
  form.elements.skill.value=skill;
  await Promise.all([loadLauncherData(),populateHarnesses(),loadFolders(),loadLauncherExperts()]);
  if (expertId && form.elements.expert) {
    form.elements.expert.value = expertId;
  }
  form.elements.use_merge_requests.checked=state.aihead?.use_merge_requests ?? true;
  $('#spawn-title').textContent=command ? tr('fleet.runCommand','Run a command') : tr('fleet.newTerminal','New terminal');
  updateLauncher();
  openDialog('#spawn-dialog');
  (command ? form.elements.cwd : (expertId && form.elements.expert ? form.elements.expert : type)).focus();
}
$('#spawn-open').onclick=action(()=>openLauncher());
$('#spawn-command-open').onclick=action(()=>openLauncher({command:true}));
$('#skill-launch').onclick=action(()=>openLauncher({skill:state.skill}));

const fleetCollapsedHosts = new Set();
function activeFleetHostLabel() {
  const list = Array.isArray(state.connections) ? state.connections : [];
  const active = list.find(c => c.id === state.conn);
  const activeName = String(active?.name || '').trim();
  if (activeName && activeName.toLowerCase() !== 'local') return activeName;
  const connId = String(state.conn || '').trim();
  if (connId && connId.toLowerCase() !== 'local') return connId;
  return 'local';
}
function terminalPeerName(t) {
  const raw = typeof t?.machine === 'string' ? t.machine.trim() : '';
  if (raw) return raw;
  const a = addr(t);
  const slash = a.indexOf('/');
  return slash > 0 ? a.slice(0, slash).trim() : '';
}
function fleetHostInfo(t) {
  const host = activeFleetHostLabel();
  const raw = terminalPeerName(t);
  if (!raw || raw.toLowerCase() === 'local' || raw.toLowerCase() === host.toLowerCase()) {
    return {key: '__local__', host, peer: '', label: host, isLocal: true, isPeer: false};
  }
  const machines = Array.isArray(state.machines) ? state.machines : [];
  const localMachine = machines.find(m => {
    if (!m || typeof m !== 'object') return false;
    const name = String(m.name || m.id || m.hostname || '').trim();
    return name === raw && (m.local === true || m.is_local === true || m.self === true);
  });
  if (localMachine) {
    return {key: '__local__', host: raw, peer: '', label: raw, isLocal: true, isPeer: false};
  }
  return {
    key: `peer:${host.toLowerCase()}/${raw.toLowerCase()}`,
    host,
    peer: raw,
    label: `${host} / ${raw}`,
    isLocal: false,
    isPeer: true,
  };
}
function renderFleet() {
  const container=$('#fleet-list'); container.replaceChildren(); const query=($('#fleet-search')?.value || '').trim().toLowerCase();
  const all=state.terminals, byId=new Map(all.map(t=>[addr(t),t]));
  const parentOf=t=>String(t.parent?.address || t.parent || '');
  const AiHead=t=>t.labels?.['aihead.role']==='head';
  const inspector=t=>t.labels?.['herdr.role']==='inspector' || !!t.labels?.['aihead.view'];
  const live=all.filter(t=>!finished(t)), children=new Map();
  for(const t of live) {const p=parentOf(t);if(p && byId.has(p)) {if(!children.has(p)) children.set(p,[]);children.get(p).push(t);}}
  const hostMap=new Map();
  const ensureHostGroup=t=>{
    const info=fleetHostInfo(t);
    let group=hostMap.get(info.key);
    if(!group) {
      group={key:info.key, host:info.host, peer:info.peer, label:info.label, isLocal:info.isLocal, isPeer:info.isPeer, live:[], finished:[]};
      hostMap.set(info.key, group);
    }
    return group;
  };
  for(const t of live) ensureHostGroup(t).live.push(t);
  if($('#show-finished')?.checked) {
    for(const t of all.filter(finished)) ensureHostGroup(t).finished.push(t);
  }
  const hostGroups=[...hostMap.values()].sort((a,b)=>{
    if(a.isLocal!==b.isLocal) return a.isLocal?-1:1;
    const aName = a.peer || a.label;
    const bName = b.peer || b.label;
    return aName.localeCompare(bName, undefined, {sensitivity:'base'}) || a.label.localeCompare(b.label);
  });
  const matches=(t, group)=>!query || JSON.stringify([label(t),addr(t),t.cwd,t.status,t.labels,t.machine,group.label,group.host,group.peer]).toLowerCase().includes(query);
  const makeRow=(t,depth)=>{
    const button=document.createElement('button'); button.title=addr(t); button.className=`fleet-row${addr(t)===state.selected?' selected':''}`; button.style.paddingLeft=`${.45+Math.min(depth,5)*.65}rem`;
    const heading=document.createElement('div'); heading.className='fleet-row-heading'; heading.append(harnessIcon(harnessOf(t)), text('strong',label(t)));
    const p=parentOf(t), parent=byId.get(p), role=t.name==='aihead-web-cockpit'?tr('fleet.cockpitServer','Cockpit Server'):AiHead(t)?'AiHead':p?`Child of ${parent?label(parent):p}`:tr('fleet.standalone','Standalone');
    heading.append(text('span',role,'fleet-badge')); button.append(heading);
    const detail=document.createElement('small'); detail.append(text('span',trStatus(status(t),status(t)),`status ${status(t).replace(/[^a-z]/g,'')}`));
    const spec=modelEffortOf(t); if(spec) detail.append(text('span',spec,'fleet-model'));
    const folder=pathBasename(t.cwd);
    const managed=AiHead(t)?`Manages ${(children.get(addr(t))||[]).length} sessions`:'';
    detail.append(document.createTextNode([managed,t.status?.kind||t.labels?.['status.kind'],t.status?.msg||t.labels?.['status.msg'],folder||addr(t)].filter(Boolean).join(' · ')));
    button.append(detail); button.onclick=()=>openTerminal(addr(t));
    // Close control is a real button sibling of the row button (not nested inside it): keyboard reachable, valid interactive nesting.
    const close=document.createElement('button'); close.type='button'; close.className='fleet-row-close';
    const closeTitle=`Close ${label(t)}`; close.title=closeTitle; close.setAttribute('aria-label',closeTitle); close.textContent='×';
    close.onclick=action(async e=>{e.stopPropagation();await closeSession(addr(t),t);});
    const item=document.createElement('div'); item.className='fleet-row-item'; item.append(button,close);
    return item;
  };
  const visibleGroups=[];
  for(const group of hostGroups) {
    const hostById=new Map(group.live.map(t=>[addr(t),t]));
    const hostChildren=new Map();
    for(const t of group.live) {
      const p=parentOf(t);
      if(p && hostById.has(p)) {
        if(!hostChildren.has(p)) hostChildren.set(p,[]);
        hostChildren.get(p).push(t);
      }
    }
    const orderedLive=[];
    const visited=new Set();
    const visit=(t,depth)=>{
      const id=addr(t); if(visited.has(id)) return; visited.add(id);
      if(!inspector(t)) orderedLive.push([t,depth]);
      for(const c of hostChildren.get(id)||[]) visit(c,depth+1);
    };
    for(const t of group.live) if(AiHead(t) && !inspector(t)) visit(t,0);
    for(const t of group.live) if(!visited.has(addr(t)) && !inspector(t) && (hostChildren.get(addr(t))||[]).length && (!parentOf(t) || !hostById.has(parentOf(t)) || inspector(hostById.get(parentOf(t))))) visit(t,0);
    for(const t of group.live) if(!visited.has(addr(t)) && !inspector(t) && (hostChildren.get(addr(t))||[]).length) visit(t,0);
    for(const t of group.live) if(!visited.has(addr(t)) && !inspector(t)) visit(t,0);
    for(const t of group.live) if(inspector(t)) orderedLive.push([t,0]);
    const liveVisible=orderedLive.filter(([t])=>matches(t, group));
    const finishedVisible=group.finished.filter(t=>matches(t, group));
    if(!liveVisible.length && !finishedVisible.length) continue;
    visibleGroups.push({group, liveVisible, finishedVisible});
  }
  const singleHost=visibleGroups.length===1;
  for(const {group, liveVisible, finishedVisible} of visibleGroups) {
    const totalVisible=liveVisible.length+finishedVisible.length;
    const attention=liveVisible.some(([t])=>{const s=status(t); return s==='blocked'||s==='error';});
    const hostSection=document.createElement('details');
    hostSection.className=`fleet-host-group${singleHost?' is-single-host':''}${group.isLocal?' is-local':' is-peer'}${attention?' has-attention':''}`;
    hostSection.dataset.host=group.label;
    hostSection.dataset.hostKey=group.key;
    if(group.peer) hostSection.dataset.peer=group.peer;
    hostSection.open=query ? true : !fleetCollapsedHosts.has(group.key);
    hostSection.addEventListener('toggle', ()=>{
      if(query) return;
      if(hostSection.open) fleetCollapsedHosts.delete(group.key);
      else fleetCollapsedHosts.add(group.key);
    });
    const summary=document.createElement('summary');
    summary.className='fleet-host-header';
    const rolePrefix=group.isPeer?'Peer':'Host';
    summary.setAttribute('aria-label', `${rolePrefix} ${group.label}, ${totalVisible} ${totalVisible===1?'terminal':'terminals'}`);
    summary.title=`${rolePrefix}: ${group.label} (${totalVisible})`;
    const chevron=document.createElement('span'); chevron.className='fleet-host-chevron'; chevron.setAttribute('aria-hidden','true');
    const dot=document.createElement('span'); dot.className='fleet-host-dot'; dot.setAttribute('aria-hidden','true');
    const headerNodes=[chevron, dot, text('span', group.label, 'fleet-host-name')];
    if(group.isPeer) headerNodes.push(text('span', 'peer', 'fleet-host-role'));
    headerNodes.push(text('span', String(totalVisible), 'fleet-host-count'));
    summary.append(...headerNodes);
    hostSection.append(summary);
    const itemsWrap=document.createElement('div');
    itemsWrap.className='fleet-host-items';
    for(const [t,depth] of liveVisible) itemsWrap.append(makeRow(t, depth));
    if(finishedVisible.length) {
      const finSection=document.createElement('details');
      finSection.className='fleet-finished-group';
      if(query || !liveVisible.length) finSection.open=true;
      finSection.append(text('summary', `${tr('fleet.finished','Finished')}  ${finishedVisible.length}`, 'group-title'));
      for(const t of finishedVisible) finSection.append(makeRow(t, 0));
      itemsWrap.append(finSection);
    }
    hostSection.append(itemsWrap);
    container.append(hostSection);
  }
  if(!container.children.length) container.append(text('p',tr('fleet.noMatching','No matching terminals.'),'fleet-empty'));
  $('#fleet-count').textContent=all.length; const select=$('#worker-parent'); if(select) { const current=select.value; select.replaceChildren(new Option(tr('fleet.selectTerminal','Select terminal'),'')); for(const t of live) select.add(new Option(label(t),addr(t))); select.value=current; }
}
async function refreshFleet() {
  if (refreshFleet.flight) { refreshFleet.again = true; return refreshFleet.flight; }
  refreshFleet.flight = (async () => {
    try {
      do {
        refreshFleet.again = false;
        const gen = typeof connectionGeneration === 'number' ? connectionGeneration : 0;
        try {
          const data=await api(`/api/terminals?all=${$('#show-finished').checked}`);
          if (typeof connectionGeneration === 'number' && gen !== connectionGeneration) continue;
          state.terminals=data.terminals||[];
          $('#hidden-count').textContent=data.hidden_finished?`(${data.hidden_finished})`:'';
          renderFleet();
          reconcileOpenTabs();
        } catch (error) {
          // A caller that overlapped this flight already set again. Swallowing
          // the render error here would drop that coalesced refresh forever.
          if (!refreshFleet.again && (typeof connectionGeneration !== 'number' || gen === connectionGeneration)) throw error;
        }
      } while (refreshFleet.again);
    } finally {
      refreshFleet.flight = null;
    }
  })();
  return refreshFleet.flight;
}
$('#fleet-search').addEventListener('input',renderFleet); $('#show-finished').addEventListener('change',action(refreshFleet));
async function health() {
  // Drop-on-overlap is intentional: a second caller returns the in-flight request
  // and does not schedule another pass. Status is polled again on the next interval.
  if (health.flight) return health.flight;
  health.flight = healthRequest().finally(() => { health.flight = null; });
  return health.flight;
}
async function healthRequest() {
  const el = $('#health');
  const gen = connectionGeneration;
  try {
    const h = await api('/api/health');
    if (gen !== connectionGeneration) return;
    if (h.stt) { sttController.updateStatus(h.stt); agentChatSTTController.updateStatus(h.stt); }
    const core = h.core || {};
    const name = core.name || core.status?.name || 'Herdr Core';
    const version = core.version || core.status?.version || '';
    const uptime = core.uptime ?? core.uptime_seconds ?? core.status?.uptime ?? '—';
    const live = state.terminals.filter(t => !finished(t)).length;
    const done = state.terminals.length - live;
    const machineList = Array.isArray(core.machines)
      ? core.machines
      : (Array.isArray(core.machines?.machines) ? core.machines.machines : state.machines);
    const machines = machineList.length || 0;
    const hostLabel = `${machines} ${machines === 1 ? 'host' : 'hosts'}`;
    const summary = `${name}${version ? ` ${version}` : ''} — Uptime: ${uptime} · Live: ${live} · Finished: ${done} · ${machines} connected ${machines === 1 ? 'machine' : 'machines'}`;
    el.classList.add('is-ok');
    el.classList.remove('is-error');
    el.title = summary;
    el.setAttribute('aria-label', summary);
    const dot = document.createElement('span');
    dot.className = 'health-dot';
    dot.setAttribute('aria-hidden', 'true');
    el.replaceChildren(
      dot,
      text('span', name, 'health-label'),
      text('span', `${live} live · ${hostLabel}`, 'health-meta'),
    );
    setConnectionStatus('connected');
  } catch (e) {
    if (gen !== connectionGeneration) return;
    const msg = `Core unavailable: ${e.message}`;
    el.classList.remove('is-ok');
    el.classList.add('is-error');
    el.title = msg;
    el.setAttribute('aria-label', msg);
    const dot = document.createElement('span');
    dot.className = 'health-dot';
    dot.setAttribute('aria-hidden', 'true');
    el.replaceChildren(
      dot,
      text('span', tr('fleet.coreOffline', 'Core offline'), 'health-label'),
      text('span', 'err', 'health-meta'),
    );
    setConnectionStatus('error', e.message);
  }
}
function paneOf(address) {
  if (state.panes.left.includes(address)) return 'left';
  if (state.panes.right.includes(address)) return 'right';
  return null;
}
function syncSplitPanes() {
  state.panes.left = state.panes.left.filter(Boolean);
  state.panes.right = state.panes.right.filter(a => a && !state.panes.left.includes(a));
  state.open = [...state.panes.left, ...state.panes.right];
  for (const side of ['left', 'right']) {
    if (!state.panes[side].includes(state.active[side])) state.active[side] = state.panes[side].at(-1) || null;
  }
  if (!state.active[state.activePane]) {
    const other = state.activePane === 'left' ? 'right' : 'left';
    if (state.active[other]) state.activePane = other;
  }
  if (!state.selected || !state.open.includes(state.selected)) {
    state.selected = state.active[state.activePane] || state.open.at(-1) || null;
  }
}
function closeTab(address) {
  state.openedFinished.delete(address);
  for (const side of ['left', 'right']) {
    const idx = state.panes[side].indexOf(address);
    if (idx !== -1) {
      state.panes[side].splice(idx, 1);
      if (state.active[side] === address) state.active[side] = state.panes[side][Math.min(idx, state.panes[side].length - 1)] || null;
    }
  }
  if (state.selected === address) state.selected = state.active[state.activePane] || state.active.left || state.active.right || null;
  syncSplitPanes();
}
function isIdleTab(address) {
  if (address === state.selected) return false;
  if (state.split && (address === state.active.left || address === state.active.right)) return false;
  if (state.openedFinished.has(address)) return false;
  const t = state.terminals.find(x => addr(x) === address);
  if (!t || finished(t)) return false;
  if (t.labels?.['aihead.role'] === 'head') return false;
  const s = status(t);
  return s === 'idle' || s === 'done';
}
function reconcileOpenTabs() {
  const closedLabels = [];
  for (const address of [...state.open]) {
    const t = state.terminals.find(x => addr(x) === address);
    if (!t || (finished(t) && !state.openedFinished.has(address))) {
      closedLabels.push(t ? label(t) : address);
      closeTab(address);
    }
  }
  if (closedLabels.length) renderFleet();
  if (closedLabels.length || state.open.length > 0) renderTerminals();
  if (closedLabels.length === 1) notice(`Closed finished tab: ${closedLabels[0]}`);
  else if (closedLabels.length > 1) notice(`Closed ${closedLabels.length} finished tabs`);
}
function moveTab(address, targetSide) {
  const fromSide = paneOf(address);
  if (!address || !fromSide || fromSide === targetSide) return;
  const idx = state.panes[fromSide].indexOf(address);
  state.panes[fromSide].splice(idx, 1);
  if (state.active[fromSide] === address) state.active[fromSide] = state.panes[fromSide][Math.min(idx, state.panes[fromSide].length - 1)] || null;
  if (!state.panes[targetSide].includes(address)) state.panes[targetSide].push(address);
  state.active[targetSide] = address;
  state.activePane = targetSide;
  state.selected = address;
  renderFleet();
  renderTerminals();
}
function makeMoveArrow(symbol, title, onMove) {
  const el = text('span', symbol, 'tab-move');
  el.setAttribute('role', 'button');
  el.setAttribute('aria-label', title);
  el.title = title;
  el.onclick = e => { e.stopPropagation(); onMove(); };
  return el;
}
function makeTabButton(address, side) {
  const button = document.createElement('button');
  const t = state.terminals.find(x => addr(x) === address);
  const isSelected = side ? address === state.active[side] : address === state.selected;
  button.setAttribute('role', 'tab');
  button.setAttribute('aria-selected', String(isSelected));
  button.dataset.address = address;
  if (side && address === state.selected && state.activePane === side) button.classList.add('focused-tab');
  button.append(text('span', label(t || {address})));
  if (side === 'left') {
    button.append(makeMoveArrow('→', 'Move to right pane', () => moveTab(address, 'right')));
  } else if (side === 'right') {
    button.append(makeMoveArrow('←', 'Move to left pane', () => moveTab(address, 'left')));
  }
  button.onclick = () => {
    const targetSide = side || paneOf(address) || 'left';
    state.active[targetSide] = address;
    state.activePane = targetSide;
    state.selected = address;
    renderFleet();
    renderTerminals();
  };
  button.addEventListener('keydown', e => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
    e.preventDefault();
    const list = side ? state.panes[side] : state.open;
    const i = list.indexOf(address);
    if (i === -1 || !list.length) return;
    const next = list[(i + (e.key === 'ArrowRight' ? 1 : -1) + list.length) % list.length];
    const targetSide = side || paneOf(next) || 'left';
    state.active[targetSide] = next;
    state.activePane = targetSide;
    state.selected = next;
    renderTerminals();
    const scope = side ? `.split-column[data-pane="${side}"] .pane-tabs` : '#terminal-tabs';
    $$(`${scope} [role=tab]`).find(b => b.getAttribute('aria-selected') === 'true')?.focus();
  });
  const close = text('span', '×', 'tab-close');
  close.setAttribute('aria-label', 'Close tab');
  close.onclick = e => { e.stopPropagation(); closeTab(address); renderFleet(); renderTerminals(); };
  button.append(close);
  return button;
}
function ensureTerminalView(address, hostContainer) {
  let view = state.views.get(address);
  if (!view) {
    const pane = document.createElement('section');
    pane.className = 'terminal-pane';
    pane.setAttribute('role', 'tabpanel');
    const head = document.createElement('div');
    head.className = 'terminal-head';
    const mode = text('span', 'CONNECTING');
    const terminal = state.terminals.find(t => addr(t) === address);
    const name = text('span', label(terminal || {address}));
    name.title = address;
    head.append(name, mode);
    pane.append(head);
    hostContainer.append(pane);
    view = new TerminalPane(pane, address, m => { mode.textContent = m === 'pty' ? 'PTY LIVE' : m === 'reconnecting' ? 'RECONNECTING' : 'SNAPSHOT FALLBACK'; }, fontSize, state.conn, {transformInput: data => (typeof consumeStickyCtrlInput === 'function' ? consumeStickyCtrlInput(data) : data)});
    view.pane = pane;
    view.nameEl = name;
    state.views.set(address, view);
  } else {
    const terminal = state.terminals.find(t => addr(t) === address);
    if (view.nameEl) view.nameEl.textContent = label(terminal || {address});
    if (view.pane.parentNode !== hostContainer) hostContainer.append(view.pane);
  }
  requestAnimationFrame(() => view.resize());
  return view;
}
function openTerminal(address) {
  if(!address) return;
  const t = state.terminals.find(x => addr(x) === address);
  if (t && finished(t)) state.openedFinished.add(address);
  else state.openedFinished.delete(address);
  let side = paneOf(address);
  if (!side) {
    side = state.split && !state.panes.right.length && state.panes.left.length ? 'right' : (state.split ? state.activePane : 'left');
    state.panes[side].push(address);
  }
  state.active[side] = address;
  state.activePane = side;
  state.selected = address;
  switchView('terminals'); renderFleet(); renderTerminals();
}
let renderedPanesLayout = null;
const splitPaneRefs = {left: null, right: null};
function nodeContains(container, target) {
  if (!container || !target) return false;
  if (container === target) return true;
  if (typeof container.contains === 'function') return container.contains(target);
  return false;
}
function findFocusedTab(container, activeEl) {
  if (!activeEl || !nodeContains(container, activeEl)) return null;
  if (typeof activeEl.closest === 'function') {
    const tab = activeEl.closest('[role="tab"]');
    if (tab?.dataset?.address) return tab.dataset.address;
  }
  for (const child of container?.children || []) {
    if (nodeContains(child, activeEl) && child.dataset?.address) return child.dataset.address;
  }
  return null;
}
function updateTabBar(container, addresses, side, focusedTab) {
  container.replaceChildren();
  let restoreButton = null;
  for (const address of addresses) {
    const btn = makeTabButton(address, side);
    container.append(btn);
    if (focusedTab && focusedTab.side === side && address === focusedTab.address) restoreButton = btn;
  }
  if (focusedTab && focusedTab.side === side) {
    return restoreButton || (container.children || []).find(b => b.getAttribute?.('aria-selected') === 'true') || null;
  }
  return null;
}
function isExternalTypingTarget(node, pane) {
  if (!node || node === document.body || node === document.documentElement) return false;
  if (pane && nodeContains(pane, node)) return false;
  if (node.isConnected === false) return false;
  const tag = String(node.tagName || '');
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || node.isContentEditable === true;
}
function renderTerminals() {
  syncSplitPanes();
  const activeEl = typeof document !== 'undefined' ? document.activeElement : null;
  let focusedTerminalAddr = null;
  let focusedTab = null;
  const tabs=$('#terminal-tabs');
  const panes=$('#terminal-panes');
  if (activeEl) {
    for (const [address, view] of state.views) {
      if (nodeContains(view.pane, activeEl)) {
        focusedTerminalAddr = address;
        break;
      }
    }
    if (!focusedTerminalAddr) {
      const focusAddr = findFocusedTab(tabs, activeEl);
      if (focusAddr) focusedTab = {side: null, address: focusAddr};
      else {
        for (const side of ['left', 'right']) {
          const sideAddr = findFocusedTab(splitPaneRefs[side]?.paneTabs, activeEl);
          if (sideAddr) { focusedTab = {side, address: sideAddr}; break; }
        }
      }
    }
  }
  const shown = state.split ? [state.active.left, state.active.right].filter(Boolean) : (state.selected ? [state.selected] : []);
  for(const [a,view] of state.views) if(!shown.includes(a)) {view.destroy();state.views.delete(a);}
  const layoutKey = state.split
    ? `split:${state.active.left || ''}|${state.active.right || ''}`
    : `focus:${state.selected || ''}`;
  const layoutMounted = renderedPanesLayout === layoutKey
    && shown.every(a => state.views.has(a))
    && (!state.split || (splitPaneRefs.left && splitPaneRefs.right));
  $('#terminal-controls').hidden=!state.selected;
  let tabFocusTarget = null;
  if (state.split) {
    tabs.hidden = true;
    tabs.replaceChildren();
    if (layoutMounted) {
      for (const side of ['left', 'right']) {
        const ref = splitPaneRefs[side];
        ref.col.classList.toggle('focused', state.activePane === side);
        tabFocusTarget = updateTabBar(ref.paneTabs, state.panes[side], side, focusedTab) || tabFocusTarget;
      }
      for (const address of shown) {
        const view = state.views.get(address);
        const terminal = state.terminals.find(t => addr(t) === address);
        if (view?.nameEl) view.nameEl.textContent = label(terminal || {address});
      }
    } else {
      panes.replaceChildren();
      panes.classList.toggle('split', true);
      for (const side of ['left', 'right']) {
        const col = document.createElement('div');
        col.className = `split-column${state.activePane === side ? ' focused' : ''}`;
        col.dataset.pane = side;
        const paneTabs = document.createElement('div');
        paneTabs.className = 'tabs pane-tabs';
        paneTabs.setAttribute('role', 'tablist');
        paneTabs.setAttribute('aria-label', side === 'left' ? 'Left pane terminals' : 'Right pane terminals');
        tabFocusTarget = updateTabBar(paneTabs, state.panes[side], side, focusedTab) || tabFocusTarget;
        col.append(paneTabs);
        const activeAddr = state.active[side];
        if (activeAddr) {
          const view = ensureTerminalView(activeAddr, col);
          view.pane.onpointerdown = () => {
            if (state.activePane !== side || state.selected !== activeAddr) {
              state.activePane = side; state.selected = activeAddr;
              $$('.split-column').forEach(el => el.classList.toggle('focused', el.dataset.pane === side));
              renderFleet();
            }
          };
        } else {
          col.append(text('div', side === 'right' ? 'Move a tab here with → or select a terminal from the fleet.' : 'Select a terminal from the fleet or move a tab here with ←.', 'empty'));
        }
        splitPaneRefs[side] = {col, paneTabs};
        panes.append(col);
      }
      renderedPanesLayout = layoutKey;
    }
  } else {
    tabs.hidden = false;
    tabFocusTarget = updateTabBar(tabs, state.open, null, focusedTab);
    if (layoutMounted) {
      if (shown.length) {
        const view = state.views.get(shown[0]);
        const terminal = state.terminals.find(t => addr(t) === shown[0]);
        if (view?.nameEl) view.nameEl.textContent = label(terminal || {address: shown[0]});
      }
    } else {
      splitPaneRefs.left = null;
      splitPaneRefs.right = null;
      panes.replaceChildren();
      panes.classList.toggle('split', false);
      if(!shown.length) panes.append(text('div','Select a terminal from the fleet to begin.','empty'));
      else ensureTerminalView(shown[0], panes);
      renderedPanesLayout = layoutKey;
    }
  }
  const currentActive = typeof document !== 'undefined' ? document.activeElement : null;
  if (focusedTerminalAddr && state.views.has(focusedTerminalAddr)) {
    const view = state.views.get(focusedTerminalAddr);
    const previousInside = activeEl && nodeContains(view.pane, activeEl);
    const focusLeftPane = !nodeContains(view.pane, currentActive);
    if (previousInside && focusLeftPane && !isExternalTypingTarget(currentActive, view.pane)) {
      if (typeof view.term?.focus === 'function') view.term.focus();
      else if (typeof activeEl?.focus === 'function' && nodeContains(view.pane, activeEl)) activeEl.focus({preventScroll: true});
    }
  } else if (tabFocusTarget && typeof tabFocusTarget.focus === 'function' && !isExternalTypingTarget(currentActive, null)) {
    tabFocusTarget.focus({preventScroll: true});
  }
  $('#layout-toggle').textContent=state.split?tr('terminals.focusView','Focus view'):tr('terminals.splitView','Split view'); const t=state.terminals.find(x=>addr(x)===state.selected); $('#remove').disabled=!t||!finished(t); $('#keep').textContent=t?.keep?'Unkeep':tr('terminals.keep','Keep');
  const closeIdleBtn = $('#close-idle-tabs');
  if (closeIdleBtn) {
    const idleTabs = state.open.filter(isIdleTab);
    closeIdleBtn.disabled = idleTabs.length === 0;
    closeIdleBtn.setAttribute(
      'aria-label',
      idleTabs.length ? `Close ${idleTabs.length} idle ${idleTabs.length === 1 ? 'tab' : 'tabs'}` : 'Close idle tabs (none idle)',
    );
  }
}
$('#layout-toggle').onclick=()=>{
  state.split=!state.split;
  if (state.split && !state.panes.right.length && state.panes.left.length >= 2) {
    const moveAddr = state.panes.left.filter(a => a !== state.selected).at(-1);
    if (moveAddr) {
      state.panes.left = state.panes.left.filter(a => a !== moveAddr);
      state.panes.right.push(moveAddr);
      state.active.right = moveAddr;
    }
  }
  renderTerminals();
};
const closeIdleTabsBtn = $('#close-idle-tabs');
if (closeIdleTabsBtn) {
  closeIdleTabsBtn.onclick = () => {
    const idleTabs = state.open.filter(isIdleTab);
    if (!idleTabs.length) return;
    for (const address of idleTabs) closeTab(address);
    renderFleet();
    renderTerminals();
    notice(`Closed ${idleTabs.length} idle ${idleTabs.length === 1 ? 'tab' : 'tabs'} (sessions still running in fleet)`);
  };
}
async function terminalAction(endpoint,body={}) { if(!state.selected) return; await api(`${path(state.selected)}/${endpoint}`,'POST',body); const terminal=state.terminals.find(x=>addr(x)===state.selected); notice(`${endpoint} sent to ${terminal ? label(terminal) : state.selected}`); await refreshFleet(); }
$('#send-text').addEventListener('paste', action(async event => {
  const item = [...(event.clipboardData?.items || [])].find(item => item.kind === 'file');
  if (!item || !state.selected) return;
  const file = item.getAsFile();
  if (!file) return;
  event.preventDefault();
  if (file.size > 10 * 1024 * 1024) throw new Error('File exceeds 10 MiB');
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  const ext = (file.type && file.type.includes('/')) ? file.type.split('/')[1] : 'png';
  const filename = file.name || `paste.${ext}`;
  const result = await api(`${path(state.selected)}/put`, 'POST', {filename, data_base64: btoa(binary)});
  const input = $('#send-text');
  const start = input.selectionStart ?? input.value.length;
  const end = input.selectionEnd ?? input.value.length;
  const prefix = start > 0 && !/\s$/.test(input.value.slice(0, start)) ? ' ' : '';
  const insert = `${prefix}${result.path} `;
  input.value = input.value.slice(0, start) + insert + input.value.slice(end);
  input.selectionStart = input.selectionEnd = start + insert.length;
  notice(`Attached ${result.filename} -> ${result.path}`);
}));
$('#send-form').onsubmit=action(async e=>{
  e.preventDefault();
  const submit=e.submitter || e.currentTarget?.querySelector?.('button.primary');
  if(submit) submit.disabled=true;
  try {
    await terminalAction('send',{text:$('#send-text').value,force:$('#send-force').checked});
    $('#send-text').value='';
  } finally {
    if(submit) submit.disabled=false;
  }
});
$('#quick-keys').onclick=action(async e=>{
  const ctrlBtn = e.target.closest('[data-modifier="ctrl"]');
  if (ctrlBtn) {
    const next = !ctrlModifierActive;
    setCtrlModifier(next);
    if (next && e.detail > 0) state.views.get(state.selected)?.term?.focus?.();
    return;
  }
  const b=e.target.closest('[data-keys]');
  if(b) {
    let keys = b.dataset.keys.split(',');
    if (ctrlModifierActive) {
      setCtrlModifier(false);
      keys = keys.map((key, index) => (index === 0 && !key.includes('+') ? `ctrl+${key}` : key));
    }
    await terminalAction('keys',{keys});
  }
});
let ctrlModifierActive = false;
function setCtrlModifier(active) {
  ctrlModifierActive = Boolean(active);
  const btn = $('#quick-key-ctrl');
  if (btn) btn.setAttribute('aria-pressed', String(ctrlModifierActive));
}
function consumeStickyCtrlInput(data) {
  if (!ctrlModifierActive) return data;
  setCtrlModifier(false);
  return applyCtrlModifier(data);
}
$('#quick-keys').addEventListener('mousedown', e => {
  if (e.target.closest('[data-modifier="ctrl"], [data-keys]')) e.preventDefault();
});
$('#interrupt').onclick=action(()=>terminalAction('interrupt'));
$('#keep').onclick=action(()=>{const t=state.terminals.find(x=>addr(x)===state.selected); return terminalAction('keep',{keep:!t?.keep});});
function addLabelRow(key='', value='') { const row=document.createElement('div'); row.className='label-row'; const k=document.createElement('input'), v=document.createElement('input'), remove=text('button','×'); k.placeholder='Key'; k.setAttribute('aria-label','Label key'); k.value=key; v.placeholder='Value'; v.setAttribute('aria-label','Label value'); v.value=value; remove.type='button'; remove.setAttribute('aria-label','Remove label'); remove.onclick=()=>row.remove(); row.append(k,v,remove); $('#label-rows').append(row); }
$('#label-add').onclick=()=>addLabelRow();
$('#labels').onclick=()=>{const t=state.terminals.find(x=>addr(x)===state.selected);$('#label-rows').replaceChildren(); for(const [k,v] of Object.entries(t?.labels||{})) addLabelRow(k,v); openDialog('#labels-dialog');};
$('#labels-form').onsubmit=action(async e=>{e.preventDefault();const labels={}; for(const row of $('#label-rows').children) {const [k,v]=row.querySelectorAll('input'); if(k.value.trim()) labels[k.value.trim()]=v.value;} await terminalAction('label',{labels});$('#labels-dialog').close();});
$('#kill').onclick=()=>openDialog('#kill-dialog'); $('#kill-confirm').onclick=action(async()=>{if(state.selected) state.openedFinished.delete(state.selected);await terminalAction('kill');$('#kill-dialog').close();});
async function closeSession(address, t=state.terminals.find(x=>addr(x)===address)) {
  if(!address) return;
  const head=!!t && t.labels?.['aihead.role']==='head';
  const message=`Close ${t?label(t):address}?`+(head?' WARNING: this is an AiHead session; its managed child sessions are NOT killed and will become orphans.':'');
  if(!await confirmDeletion(message)) return;
  if(t && !finished(t)) {
    try { await api(`${path(address)}/kill`,'POST',{}); } catch(error) { if(error.status!==404 && error.status!==409) throw error; }
  }
  try { await api(path(address),'DELETE'); }
  catch(error) {
    if(error.status===404 || error.status===409) { /* already gone */ }
    else if(t && !finished(t)) {
      // Kill may still be settling; retry the delete once.
      try { await api(path(address),'DELETE'); }
      catch(retry) {
        if(retry.status===404) { /* gone on retry */ }
        else {
          // 409 on retry means the session is still alive (kill not settled or refused); surface it and refresh rather than pretend it is gone.
          await refreshFleet(); renderTerminals();
          throw retry;
        }
      }
    } else throw error;
  }
  state.openedFinished.delete(address); closeTab(address); await refreshFleet(); renderTerminals();
}
$('#remove').onclick=action(async()=>{const address=state.selected;await api(path(address),'DELETE');closeTab(address);await refreshFleet();renderTerminals();});
async function loadFolders() {
  const data=await api('/api/folders'), form=$('#spawn-form'), chips=$('#folder-chips'), options=$('#folder-options');
  const {cwd, terminal_type, skill}=form.elements;
  const defaultFolder=data.default_folder||'';
  let cwdEdited=false;
  const prefill=()=>{
    if(!cwdEdited) cwd.value=(terminal_type.value==='agent' || terminal_type.value==='expert') ? defaultFolder : data.shell_default_folder ?? defaultFolder;
  };
  prefill();
  cwd.oninput=()=>{cwdEdited=true;};
  terminal_type.onchange=()=>{prefill();updateLauncher();};
  skill.onchange=updateLauncher;
  chips.replaceChildren(); options.replaceChildren();
  for(const folder of new Set([...(data.favorites||[]),...(data.recent||[])])) {
    options.append(new Option(folder,folder));
    const button=text('button',folder,'folder-chip'); button.type='button'; button.title=folder;
    button.onclick=()=>{cwdEdited=true;cwd.value=folder;suggestSessionName();}; chips.append(button);
  }
}
const folderDialog=$('#folder-dialog'), folderEntries=$('#folder-entries');
const folderRoots=$('#folder-roots'), folderParent=$('#folder-parent'), folderUse=$('#folder-use');
let folderRequest=0, selectedFolder=null, folderFastLaunch=false, folderCurrentEntries=[], folderActiveTab='browse';
function updateFolderUseLabel(path) {
  if (!folderUse) return;
  const label = path ? `Use ${folderBasename(path)}` : 'Use this folder';
  folderUse.textContent = label;
  folderUse.title = path || '';
}
function renderFolderBreadcrumbs(currentPath) {
  const bar = $('#folder-breadcrumbs');
  if (!bar || typeof bar.replaceChildren !== 'function') return;
  bar.replaceChildren();
  const rootBtn = text('button', 'Roots', 'folder-crumb');
  rootBtn.type = 'button';
  rootBtn.onclick = () => browseFolders(null);
  bar.append(rootBtn);
  if (!currentPath) return;
  const isWin = /^[A-Za-z]:/.test(currentPath);
  const sep = isWin ? '\\' : '/';
  const rawParts = currentPath.split(/[\\/]/).filter(Boolean);
  let acc = isWin ? '' : '/';
  rawParts.forEach((part, idx) => {
    bar.append(text('span', '/', 'folder-crumb-sep'));
    acc = isWin ? (idx === 0 ? `${part}\\` : `${acc.replace(/\\$/, '')}\\${part}`) : (acc === '/' ? `/${part}` : `${acc}/${part}`);
    const target = acc;
    const btn = text('button', part, idx === rawParts.length - 1 ? 'folder-crumb active' : 'folder-crumb');
    btn.type = 'button';
    btn.title = target;
    btn.onclick = () => browseFolders(target);
    bar.append(btn);
  });
}
function renderFolderEntries(entries, { truncated = false, hasPath = false } = {}) {
  const status = $('#folder-status');
  const filterVal = ($('#folder-filter')?.value || '').trim().toLowerCase();
  const list = filterVal ? entries.filter(e => String(e.name || '').toLowerCase().includes(filterVal)) : entries;
  folderEntries.replaceChildren();
  for (const entry of list) {
    const row = document.createElement('li'), button = document.createElement('button');
    button.type = 'button';
    button.className = 'folder-entry-btn';
    button.innerHTML = '<svg class="md-icon md-icon-muted" viewBox="0 0 24 24" aria-hidden="true"><path d="M10 4H4c-1.1 0-1.99.9-1.99 2L2 18c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V8c0-1.1-.9-2-2-2h-8l-2-2z"/></svg>';
    button.append(text('span', entry.name));
    button.onclick = () => browseFolders(entry.path);
    row.append(button);
    folderEntries.append(row);
  }
  if (!status) return;
  if (filterVal && !list.length) {
    status.textContent = `No folders matching "${filterVal}".`;
  } else {
    status.textContent = truncated ? 'Only some folders are shown. You can also type a path in the launcher.' :
      list.length ? '' : hasPath ? 'No visible subfolders.' : 'No browse roots available.';
  }
}
function renderFolderSidebar() {
  const favWrap = $('#folder-sidebar-favorites'), favGroup = $('#folder-sidebar-favorites-group');
  const recWrap = $('#folder-sidebar-recent'), recGroup = $('#folder-sidebar-recent-group');
  const favorites = Array.isArray(state.folders?.favorites) ? state.folders.favorites : [];
  const recent = [...new Set([...readQuickRecentFolders(), ...(Array.isArray(state.folders?.recent) ? state.folders.recent : [])])];
  if (favWrap && typeof favWrap.replaceChildren === 'function') {
    favWrap.replaceChildren();
    if (favGroup) favGroup.hidden = !favorites.length;
    for (const folder of favorites) {
      const btn = text('button', folderBasename(folder), 'folder-sidebar-btn');
      btn.type = 'button'; btn.title = folder;
      btn.onclick = () => browseFolders(folder);
      favWrap.append(btn);
    }
  }
  if (recWrap && typeof recWrap.replaceChildren === 'function') {
    recWrap.replaceChildren();
    if (recGroup) recGroup.hidden = !recent.length;
    for (const folder of recent.slice(0, 6)) {
      const btn = text('button', folderBasename(folder), 'folder-sidebar-btn');
      btn.type = 'button'; btn.title = folder;
      btn.onclick = () => browseFolders(folder);
      recWrap.append(btn);
    }
  }
}
function setFolderModeTab(tab) {
  folderActiveTab = tab === 'quick' ? 'quick' : 'browse';
  const tabs = $('#folder-mode-tabs');
  const browsePane = $('#folder-pane-browse');
  const quickPane = $('#folder-fast-launch');
  const tabBrowse = $('#folder-tab-browse');
  const tabQuick = $('#folder-tab-quick');
  if (tabs) tabs.hidden = !folderFastLaunch;
  const showQuick = folderFastLaunch && folderActiveTab === 'quick';
  if (browsePane) browsePane.hidden = showQuick;
  if (quickPane) quickPane.hidden = !showQuick;
  if (tabBrowse) tabBrowse.setAttribute?.('aria-selected', String(!showQuick));
  if (tabQuick) tabQuick.setAttribute?.('aria-selected', String(showQuick));
}
async function browseFolders(path) {
  const request=++folderRequest;
  const status=$('#folder-status'), location=$('#folder-path');
  if(folderEntries.contains(document.activeElement) || document.activeElement===folderParent) {
    folderRoots.focus();
  }
  selectedFolder=null;
  folderCurrentEntries=[];
  folderParent.disabled=folderUse.disabled=true;
  updateFolderUseLabel('');
  folderEntries.replaceChildren();
  location.textContent=path || 'Allowed browse roots';
  renderFolderBreadcrumbs(path || '');
  const filterInput=$('#folder-filter');
  if(filterInput) filterInput.value='';
  status.textContent='Loading folders…';
  try {
    const query=new URLSearchParams(path ? {path} : {});
    const data=await api('/api/folders/browse?' + query);
    if(!folderDialog.open || request!==folderRequest) return;
    selectedFolder=data.path;
    folderCurrentEntries=Array.isArray(data.directories) ? data.directories : [];
    location.textContent=data.path || 'Allowed browse roots';
    renderFolderBreadcrumbs(data.path || '');
    const pathInput=$('#folder-path-input');
    if(pathInput) pathInput.value=data.path || '';
    folderUse.disabled=!data.path;
    updateFolderUseLabel(data.path || '');
    folderParent.disabled=!data.parent;
    folderParent.onclick=()=>browseFolders(data.parent);
    renderFolderEntries(folderCurrentEntries, { truncated: data.truncated, hasPath: !!data.path });
  } catch(error) {
    if(folderDialog.open && request===folderRequest) {
      status.textContent=error.message + ' Choose Browse roots to try another location.';
    }
  }
}
$('#folder-browse').onclick=async ()=>{
  const cwd=$('#spawn-form').elements.cwd;
  const tauriInvoke=typeof window!=='undefined' && (window.__TAURI__?.core?.invoke || window.__TAURI_INTERNALS__?.invoke?.bind(window.__TAURI_INTERNALS__));
  const isWindows=/Win/i.test(navigator.userAgentData?.platform || navigator.platform || navigator.userAgent || '');
  if(tauriInvoke && isWindows) {
    try {
      const picked=await tauriInvoke('pick_local_folder');
      if(picked) {
        cwd.value=picked;
        cwd.dispatchEvent(new Event('input', {bubbles: true}));
      }
      return;
    } catch(_err) {
      // Fall back to the web folder dialog if native picker fails or is unsupported.
    }
  }
  renderFolderSidebar();
  setFolderModeTab('browse');
  folderDialog.showModal();
  browseFolders(cwd.value.trim());
};
// Fast launch: the shared Browse dialog shows Recent folders, Launch harness, Skills & Experts rows and launches with defaults.
const QUICK_RECENT_FOLDERS_KEY = 'cockpit.quick.recentFolders';
const QUICK_RECENT_FOLDERS_LIMIT = 5;
const QUICK_DEFAULT_HARNESSES = ['agy', 'pi', 'claude', 'codex', 'opencode', 'hermes', 'kilo'];

function normalizeQuickFolderPath(raw) {
  const trimmed = String(raw || '').trim();
  if (!trimmed) return '';
  if (trimmed === '/' || /^[A-Za-z]:[\\/]?$/.test(trimmed)) return trimmed;
  return trimmed.replace(/[\\/]+$/, '');
}
function folderBasename(raw) {
  const normalized = normalizeQuickFolderPath(raw);
  if (!normalized || normalized === '/' || /^[A-Za-z]:[\\/]?$/.test(normalized)) return normalized;
  const parts = normalized.split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : normalized;
}
function readQuickRecentFolders() {
  try {
    if (typeof localStorage === 'undefined') return [];
    const parsed = JSON.parse(localStorage.getItem(QUICK_RECENT_FOLDERS_KEY) || '[]');
    if (!Array.isArray(parsed)) return [];
    const seen = new Set();
    const out = [];
    for (const item of parsed) {
      const normalized = normalizeQuickFolderPath(item);
      if (!normalized || seen.has(normalized)) continue;
      seen.add(normalized);
      out.push(normalized);
      if (out.length >= QUICK_RECENT_FOLDERS_LIMIT) break;
    }
    return out;
  } catch {
    return [];
  }
}
function recordQuickRecentFolder(raw) {
  const normalized = normalizeQuickFolderPath(raw);
  if (!normalized) return;
  const next = [normalized, ...readQuickRecentFolders().filter(p => p !== normalized)].slice(0, QUICK_RECENT_FOLDERS_LIMIT);
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(QUICK_RECENT_FOLDERS_KEY, JSON.stringify(next));
    }
  } catch {
    /* Storage may be unavailable. */
  }
  renderFolderFastRecentFolders();
}
function quickAvailableHarnesses() {
  const catalogNames = Object.keys(state.harnesses || {});
  return catalogNames.length ? catalogNames : QUICK_DEFAULT_HARNESSES;
}
function renderFolderFastHarnesses() {
  const wrap = $('#folder-quick-harnesses');
  const group = $('#folder-quick-harnesses-group');
  if (!wrap) return;
  if (typeof wrap.replaceChildren === 'function') wrap.replaceChildren();
  else wrap.innerHTML = '';
  const names = quickAvailableHarnesses();
  if (!names.length) {
    if (group) group.hidden = true;
    return;
  }
  if (group) group.hidden = false;
  for (const name of names) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'chip md-chip folder-quick-harness-btn';
    btn.title = `${typeof t === 'function' ? t('quick.launchHarness', 'Launch harness') : 'Launch harness'}: ${name}`;
    if (btn.dataset) btn.dataset.fastHarness = name;
    if (typeof harnessIcon === 'function') btn.append(harnessIcon(name));
    const label = document.createElement('span');
    label.textContent = name;
    btn.append(label);
    btn.onclick = () => runFastLaunch({ harness: name });
    wrap.append(btn);
  }
}
function renderFolderFastRecentFolders() {
  const wrap = $('#folder-quick-recent');
  const group = $('#folder-quick-recent-group');
  if (!wrap) return;
  if (typeof wrap.replaceChildren === 'function') wrap.replaceChildren();
  else wrap.innerHTML = '';
  const recent = readQuickRecentFolders();
  if (!recent.length) {
    if (group) group.hidden = true;
    return;
  }
  if (group) group.hidden = false;
  for (const folder of recent) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'chip md-chip folder-quick-recent-btn';
    btn.title = folder;
    if (btn.dataset) btn.dataset.recentFolder = folder;
    const label = document.createElement('span');
    label.textContent = folderBasename(folder);
    btn.append(label);
    btn.onclick = () => {
      selectedFolder = folder;
      const input = $('#folder-path-input');
      if (input) {
        input.value = folder;
        input.focus();
      }
      if (folderUse) folderUse.disabled = !selectedFolder;
    };
    wrap.append(btn);
  }
}
function renderFolderFastExperts() {
  const wrap = $('#folder-quick-experts');
  const group = $('#folder-quick-experts-group');
  if (!wrap) return;
  wrap.innerHTML = '';
  const experts = Array.isArray(state.experts) ? state.experts : [];
  if (!experts.length) {
    if (group) group.hidden = true;
    return;
  }
  if (group) group.hidden = false;
  for (const exp of experts) {
    const id = exp.id || exp.name;
    if (!id) continue;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'chip md-chip';
    btn.innerHTML = `<svg class="md-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2a2 2 0 0 1 2 2c0 .74-.4 1.39-1 1.73V7h1a7 7 0 0 1 7 7h1a1 1 0 0 1 1 1v3a1 1 0 0 1-1 1h-1v1a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-1H2a1 1 0 0 1-1-1v-3a1 1 0 0 1 1-1h1a7 7 0 0 1 7-7h1V5.73c-.6-.34-1-.99-1-1.73a2 2 0 0 1 2-2zM7.5 13A2.5 2.5 0 0 0 5 15.5 2.5 2.5 0 0 0 7.5 18a2.5 2.5 0 0 0 2.5-2.5A2.5 2.5 0 0 0 7.5 13zm9 0a2.5 2.5 0 0 0-2.5 2.5 2.5 2.5 0 0 0 2.5 2.5 2.5 2.5 0 0 0 2.5-2.5 2.5 2.5 0 0 0-2.5-2.5z"/></svg>`;
    const label = document.createElement('span');
    label.textContent = exp.name || id;
    btn.append(label);
    btn.dataset.fastExpert = id;
    btn.onclick = () => runFastLaunch({ expert: id });
    wrap.append(btn);
  }
}
async function runFastLaunch({ skill = null, expert = null, harness: directHarness = null } = {}) {
  const typed = $('#folder-path-input')?.value?.trim();
  const target = typed || selectedFolder;
  if (!target) {
    notice('Select or type a folder path first.');
    $('#folder-path-input')?.focus();
    return;
  }
  recordQuickRecentFolder(target);
  const button = $('#fast-aihead-open');
  folderFastLaunch = false;
  const panel = $('#folder-fast-launch');
  if (panel) panel.hidden = true;
  if (folderUse) folderUse.hidden = false;
  folderDialog.close();
  if (button) button.disabled = true;
  try {
    let result;
    if (directHarness) {
      const payload = { cwd: target, harness: directHarness };
      result = await api('/api/agents/launch', 'POST', payload);
    } else if (expert) {
      result = await api(`/api/experts/${encodeURIComponent(expert)}/launch`, 'POST', { cwd: target });
    } else if (skill && skill !== 'aihead') {
      result = await api('/api/workflows/launch', 'POST', { cwd: target, skill, intent: '', allow_standalone: true });
    } else {
      result = await api('/api/aihead/ensure', 'POST', { cwd: target });
    }
    await refreshFleet();
    const launchedAddress = result.address || result.terminal?.address;
    if (launchedAddress) openTerminal(launchedAddress);
    else notice(result.reason || result.state || 'Launch did not return a terminal address');
  } catch (error) {
    notice(error.message);
  } finally {
    if (button) button.disabled = false;
  }
}
$('#fast-aihead-open').onclick=action(()=>{
  folderFastLaunch=true;
  if(folderUse) folderUse.hidden=true;
  const input=$('#folder-path-input');
  if(input) input.value=selectedFolder||'';
  renderFolderSidebar();
  renderFolderFastHarnesses();
  renderFolderFastRecentFolders();
  renderFolderFastExperts();
  setFolderModeTab('browse');
  if(typeof populateHarnesses==='function' && !Object.keys(state.harnesses||{}).length) {
    populateHarnesses().catch(()=>{});
  }
  if(typeof loadLauncherExperts==='function') {
    loadLauncherExperts().then(()=>{if(folderFastLaunch) renderFolderFastExperts();});
  }
  folderDialog.showModal();
  browseFolders(null);
});
folderDialog.addEventListener('close',()=>{
  folderFastLaunch=false;
  setFolderModeTab('browse');
  const panel=$('#folder-fast-launch');
  if(panel) panel.hidden=true;
  if(folderUse) folderUse.hidden=false;
});
$('#folder-tab-browse')?.addEventListener?.('click',()=>setFolderModeTab('browse'));
$('#folder-tab-quick')?.addEventListener?.('click',()=>setFolderModeTab('quick'));
$('#folder-path-toggle')?.addEventListener?.('click',()=>{
  const input=$('#folder-path-input'), toggle=$('#folder-path-toggle');
  if(!input) return;
  input.hidden=!input.hidden;
  if(toggle) toggle.setAttribute('aria-expanded', String(!input.hidden));
  if(!input.hidden) input.focus();
});
$('#folder-filter')?.addEventListener?.('input',()=>{
  renderFolderEntries(folderCurrentEntries, { hasPath: !!selectedFolder });
});
$('#folder-path-input')?.addEventListener?.('input',e=>{
  selectedFolder=e.target.value.trim();
  if(folderUse) folderUse.disabled=!selectedFolder;
  updateFolderUseLabel(selectedFolder);
});
$('#folder-path-input')?.addEventListener?.('keydown',e=>{
  if(e.key==='Enter'){
    e.preventDefault();
    const val=e.target.value.trim();
    if(val) browseFolders(val);
  }
});
document.querySelectorAll?.('#folder-quick-skills [data-fast-skill]')?.forEach(btn=>{
  btn.addEventListener('click',()=>runFastLaunch({skill:btn.dataset.fastSkill}));
});
folderRoots.onclick=()=>browseFolders(null);
folderUse.onclick=async()=>{
  if(!selectedFolder) return;
  if(folderFastLaunch) {
    await runFastLaunch({skill:'aihead'});
    return;
  }
  const cwd=$('#spawn-form').elements.cwd;
  cwd.value=selectedFolder;
  cwd.dispatchEvent(new Event('input'));
  folderDialog.close();
};
async function loadLauncherData() {
  const [skills,head]=await Promise.all([api('/api/skills'),api('/api/aihead')]);
  state.skills=skills.skills||[];
  state.models=head.harness_models||head.available_models?.core||head.available_models?.herdr||{};
  state.aihead=head;
}
async function loadLauncherExperts() {
  try {
    const data = await api('/api/experts');
    state.experts = Array.isArray(data.experts) ? data.experts : [];
  } catch {
    state.experts = [];
  }
  const select = $('#spawn-expert-select');
  if (!select || typeof select.replaceChildren !== 'function') return;
  const prev = select.value;
  select.replaceChildren(new Option(state.experts.length ? 'Choose an expert…' : 'No experts available', ''));
  for (const exp of state.experts) {
    const parts = [exp.harness, exp.model].filter(Boolean);
    const labelText = parts.length ? `${exp.name} (${parts.join(' · ')})` : exp.name;
    select.add(new Option(labelText, exp.id));
  }
  if (prev && state.experts.some(e => e.id === prev)) select.value = prev;
  const emptyHint = $('#spawn-expert-empty');
  if (emptyHint) emptyHint.hidden = state.experts.length > 0;
}
function setSpawnError(message='') {
  const el=$('#spawn-error');
  el.textContent=message;
  el.hidden=!message;
}
function selectedLauncherExpert(form) {
  const expertId = form?.elements?.expert?.value || '';
  if (!expertId) return null;
  return (state.experts || []).find(item => item.id === expertId) || null;
}
function effectiveLauncherHarness(form, skill) {
  if (form.elements.harness.value) return form.elements.harness.value;
  if (form.elements.terminal_type?.value === 'expert') {
    const exp = selectedLauncherExpert(form);
    if (exp?.harness) return exp.harness;
    return state.aihead?.binding?.kind || '';
  }
  const fallback = state.skills.find(s=>s.name===skill)?.default_binding?.harness || state.aihead?.binding?.kind || '';
  if (skill === 'aihead' && runConfigState && fallback && runConfigState.harnesses?.[fallback] === false) return '';
  return fallback;
}
function syncCustomModelInput() {
  const form=$('#spawn-form');
  const isCustom=form.elements.model_select.value==='__custom__';
  $('#spawn-model-custom-wrap').hidden=!isCustom;
  form.elements.model_custom.disabled=!isCustom;
  const rcWrap=$('#rc-host-model-custom-wrap'), rcInput=$('#rc-host-model-custom');
  if (rcWrap) rcWrap.hidden=!isCustom;
  if (rcInput) {
    rcInput.disabled=!isCustom;
    if (!isCustom) rcInput.value='';
  }
}
function updateLauncherModels({preferredModel='', preserveSelection=false}={}) {
  const form=$('#spawn-form'), skill=form.elements.skill.value;
  const harness=effectiveLauncherHarness(form, skill);
  const showAll=Boolean($('#spawn-model-show-all')?.checked);
  let raw=showAll && harness && typeof knownModelsForHarness==='function'
    ? knownModelsForHarness(harness)
    : (state.models[harness]||[]);
  let restrictedSet=null;
  if (!showAll && skill === 'aihead' && runConfigState && harness && runConfigState.models?.[harness]) {
    const entry=runConfigState.models[harness];
    if (entry.unrestricted) {
      raw=typeof knownModelsForHarness==='function' ? knownModelsForHarness(harness) : raw;
    } else {
      restrictedSet=new Set(entry.selected);
      raw=[...entry.selected];
    }
  }
  const models=(Array.isArray(raw)?raw:Object.keys(raw)).map(item=>typeof item==='string'?item:(item.model||item.id)).filter(Boolean);
  const select=form.elements.model_select;
  const prevValue=preserveSelection ? select.value : '';
  const prevCustom=preserveSelection ? (form.elements.model_custom?.value || '') : '';
  select.replaceChildren(new Option(models.length ? 'Default / Auto' : 'Default / Auto (no configured models)', ''));
  const seen=new Set();
  for(const model of models) {
    if(seen.has(model)) continue;
    seen.add(model);
    select.add(new Option(model, model));
  }
  const allowPreferred=preferredModel && !seen.has(preferredModel) && (!restrictedSet || restrictedSet.has(preferredModel));
  if(allowPreferred) {
    select.add(new Option(`${preferredModel} (default)`, preferredModel));
    seen.add(preferredModel);
  }
  select.add(new Option('Custom model...', '__custom__'));
  if(preserveSelection && prevValue && (prevValue==='__custom__' || seen.has(prevValue))) select.value=prevValue;
  else if(preferredModel && seen.has(preferredModel)) select.value=preferredModel;
  else if(skill && skill!=='aihead' && models.length) select.value=models[0];
  else select.value='';
  if (form.elements.model_custom) form.elements.model_custom.value=select.value==='__custom__' ? prevCustom : '';
  syncCustomModelInput();
  if (typeof syncHostBindingMirror === 'function') syncHostBindingMirror();
}
function updateLauncherEffort(form, skill) {
  const isExpert = form.elements.terminal_type?.value === 'expert' && !form.elements.terminal_type?.disabled;
  const effectiveKind = effectiveLauncherHarness(form, skill);
  const harnessInfo = state.harnesses?.[effectiveKind];
  const supported = isExpert
    ? (harnessInfo ? Boolean(harnessInfo.effort_flag || harnessInfo.prompt_effort) : true)
    : (Boolean(skill) || Boolean(harnessInfo?.effort_flag));
  form.elements.effort.disabled=!supported;
  const hint = $('#spawn-effort-hint');
  if (hint) {
    hint.textContent = isExpert
      ? 'This harness does not support reasoning effort.'
      : 'This harness does not support effort without a skill.';
    hint.hidden=supported;
  }
  if(!supported) form.elements.effort.value='';
  if (typeof syncHostBindingMirror === 'function') syncHostBindingMirror();
}
function applySelectedExpertDefaults(form) {
  const exp = typeof selectedLauncherExpert === 'function' ? selectedLauncherExpert(form) : null;
  const preview = $('#spawn-expert-preview');
  const defaultsChip = $('#spawn-defaults');
  const submit = $('#spawn-submit');
  if (preview) {
    if (exp) {
      const desc = exp.description ? exp.description : 'No description provided.';
      const tags = Array.isArray(exp.tags) && exp.tags.length ? ` · Tags: ${exp.tags.join(', ')}` : '';
      preview.textContent = `${desc}${tags}`;
      preview.hidden = false;
    } else {
      preview.textContent = '';
      preview.hidden = true;
    }
  }
  if (defaultsChip) {
    if (exp) {
      defaultsChip.textContent = `Proposed defaults for ${exp.name}: ${exp.harness || 'auto'} · ${exp.model || 'auto'} · ${exp.effort || 'auto'} (editable below)`;
      defaultsChip.hidden = false;
    } else {
      defaultsChip.hidden = true;
    }
  }
  form.elements.harness.value = exp?.harness || '';
  form.elements.effort.value = exp?.effort || '';
  updateLauncherEffort(form, '');
  updateLauncherModels({preferredModel: exp?.model || ''});
  if (submit) submit.disabled = !exp;
  suggestSessionName();
}
function updateLauncher() {
  const form=$('#spawn-form'), type=form.elements.terminal_type;
  const command=type.disabled, agent=type.value==='agent' && !command, expert=type.value==='expert' && !command;
  const skill=agent ? form.elements.skill.value : '';
  const binding=state.skills.find(s=>s.name===skill)?.default_binding||{};
  setSpawnError('');
  $('#spawn-type-field').hidden=command;
  $('#spawn-folder').hidden=!command&&!type.value;
  $('#spawn-name').hidden=!agent&&!expert&&!command;
  $('#spawn-command').hidden=!command;
  if ($('#spawn-command-advanced')) $('#spawn-command-advanced').hidden=!command;
  if ($('#spawn-agent-advanced')) $('#spawn-agent-advanced').hidden=!(agent || expert);
  if ($('#spawn-advanced')) $('#spawn-advanced').hidden=!command && !type.value;
  if ($('#spawn-skill-helper')) $('#spawn-skill-helper').hidden=!agent;
  if ($('#spawn-expert-section')) $('#spawn-expert-section').hidden=!expert;
  if ($('#spawn-expert-empty')) $('#spawn-expert-empty').hidden=!expert || (Array.isArray(state.experts) && state.experts.length > 0);
  if ($('#spawn-skill-select-wrap')) $('#spawn-skill-select-wrap').hidden=expert;
  if ($('#spawn-expert-task-wrap')) $('#spawn-expert-task-wrap').hidden=!expert;
  const agentLegend = $('#spawn-agent legend');
  if (agentLegend) agentLegend.textContent=expert ? 'Expert launch options (editable)' : 'Harness options';
  $('#spawn-agent').hidden=$('#spawn-agent').disabled=!(agent || expert);
  $('#spawn-submit').disabled=!command && (!type.value || (expert && !form.elements.expert?.value));
  $('#spawn-skill').hidden=!skill;
  $('#spawn-defaults').hidden=!skill && !expert;
  $('#spawn-automode').hidden=$('#spawn-merge-requests').hidden=skill!=='aihead';
  $('#spawn-standalone').hidden=!skill||skill==='aihead';
  const advSummary=$('#spawn-advanced-summary');
  if (advSummary) {
    if (agent || expert) {
      const h = binding.harness || form.elements.harness?.value || 'auto';
      const m = binding.model || form.elements.model_select?.value || 'auto';
      const e = binding.effort || form.elements.effort?.value || 'auto';
      advSummary.textContent = `${h} · ${m} · ${e}`;
    } else if (command) {
      advSummary.textContent = 'name · template · keep';
    } else {
      advSummary.textContent = '';
    }
  }
  const needsTask=!!skill&&skill!=='aihead';
  form.elements.intent.required=needsTask;
  $('#spawn-intent-label').textContent=`Task / Objective / Intent (${needsTask ? 'required' : 'optional'})`;
  if (expert) {
    spawnActiveTab='launch';
    syncLauncherHarnessOptions(form, false);
    if (typeof applySelectedExpertDefaults === 'function') applySelectedExpertDefaults(form);
    syncSpawnTabs(false);
    return;
  }
  if ($('#spawn-expert-preview')) $('#spawn-expert-preview').hidden=true;
  if (skill === 'aihead') {
    ensureRunConfigState();
    syncLauncherHarnessOptions(form, true);
    const defaultHarness=binding.harness||'';
    form.elements.harness.value=(defaultHarness && runConfigState?.harnesses?.[defaultHarness] !== false) ? defaultHarness : '';
  } else {
    spawnActiveTab='launch';
    syncLauncherHarnessOptions(form, false);
    form.elements.harness.value=binding.harness||'';
  }
  form.elements.effort.value=binding.effort||'';
  $('#spawn-defaults').textContent=`Defaults for /${skill}: ${binding.harness||'auto'} · ${binding.model||'auto'} · ${binding.effort||'auto'} (you can override below)`;
  updateLauncherEffort(form, skill);
  updateLauncherModels({preferredModel:binding.model||''});
  syncSpawnTabs(skill === 'aihead');
  if (skill === 'aihead') renderRunConfig();
  suggestSessionName();
}
let spawnActiveTab = 'launch';
let runConfigState = null;
const DEFAULT_RUN_SKILLS = ['ergo', 'orchestration', 'council', 'direct'];
function normalizeModelList(raw) {
  const list = Array.isArray(raw) ? raw : Object.keys(raw || {});
  return list.map(item => typeof item === 'string' ? item : (item?.model || item?.id || '')).map(s => s.trim()).filter(Boolean);
}
function knownModelsForHarness(harness) {
  const head = state.aihead || {};
  const baseMap = head.available_models?.core ?? head.available_models?.herdr ?? {};
  const sources = [
    head.known_harness_models?.[harness],
    state.models?.[harness],
    head.harness_models?.[harness],
    baseMap?.[harness],
    runConfigState?.models?.[harness]?.custom,
  ];
  const seen = new Set(), out = [];
  for (const src of sources) {
    for (const model of normalizeModelList(src)) {
      if (!seen.has(model)) { seen.add(model); out.push(model); }
    }
  }
  return out;
}
function ensureRunConfigState() {
  if (runConfigState) return runConfigState;
  const head = state.aihead || {};
  const skillOrder = Array.isArray(head.available_skills) && head.available_skills.length
    ? [...head.available_skills]
    : [...DEFAULT_RUN_SKILLS];
  const harnessSet = new Set([
    ...Object.keys(state.harnesses || {}),
    ...Object.keys(head.known_harness_models || {}),
    ...Object.keys(state.models || {}),
    ...(head.disabled_harnesses || []),
  ]);
  const harnessOrder = [...harnessSet];
  const disabledSet = new Set(head.disabled_harnesses || []);
  const harnesses = {}, defaultHarnesses = {};
  for (const h of harnessOrder) {
    const enabled = !disabledSet.has(h);
    harnesses[h] = enabled;
    defaultHarnesses[h] = enabled;
  }
  const baseMap = head.available_models?.core !== undefined && head.available_models?.core !== null
    ? head.available_models.core
    : (head.available_models?.herdr || null);
  const models = {};
  for (const h of harnessOrder) {
    const hasConfigured = !!(baseMap && Object.hasOwn(baseMap, h) && Array.isArray(baseMap[h]));
    const baseList = hasConfigured ? normalizeModelList(baseMap[h]) : [];
    models[h] = {
      unrestricted: !hasConfigured,
      selected: new Set(baseList),
      custom: [],
      baseUnrestricted: !hasConfigured,
      baseSelected: new Set(baseList),
    };
  }
  runConfigState = {
    skillOrder,
    skills: new Set(skillOrder),
    harnessOrder,
    harnesses,
    defaultHarnesses,
    models,
  };
  return runConfigState;
}
function buildRunConfigPayload() {
  if (!runConfigState) return null;
  const payload = {};
  const {skillOrder, skills, harnessOrder, harnesses, defaultHarnesses, models} = runConfigState;
  const skillsCustomized = skills.size !== skillOrder.length || skillOrder.some(s => !skills.has(s));
  if (skillsCustomized && skills.size > 0) {
    payload.skills = skillOrder.filter(s => skills.has(s));
  }
  const harnessesCustomized = harnessOrder.some(h => harnesses[h] !== defaultHarnesses[h]);
  if (harnessesCustomized && harnessOrder.some(h => harnesses[h])) {
    payload.harnesses = Object.fromEntries(harnessOrder.map(h => [h, !!harnesses[h]]));
  }
  const customModels = {};
  for (const h of harnessOrder) {
    const entry = models[h];
    if (!entry) continue;
    const changed = entry.unrestricted !== entry.baseUnrestricted
      || (!entry.unrestricted && (entry.selected.size !== entry.baseSelected.size || [...entry.selected].some(m => !entry.baseSelected.has(m))));
    if (!changed) continue;
    customModels[h] = entry.unrestricted ? knownModelsForHarness(h) : [...entry.selected];
  }
  if (Object.keys(customModels).length > 0) {
    payload.models = customModels;
  }
  return Object.keys(payload).length > 0 ? payload : null;
}
function syncLauncherHarnessOptions(form, filterByRunConfig) {
  const select = form?.elements?.harness;
  if (!select || typeof select.replaceChildren !== 'function' || typeof Option !== 'function') return;
  const allNames = Object.keys(state.harnesses || {});
  const names = allNames.length ? allNames : (runConfigState?.harnessOrder || []);
  if (!names.length) return;
  const allowed = filterByRunConfig && runConfigState?.harnesses
    ? names.filter(h => runConfigState.harnesses[h] !== false)
    : names;
  const old = select.value;
  select.replaceChildren(new Option('Default', ''));
  for (const name of allowed) select.add(new Option(name, name));
  select.value = allowed.includes(old) ? old : '';
}
function syncHostBindingMirror() {
  const form = $('#spawn-form');
  const rcHarness = $('#rc-host-harness'), rcModel = $('#rc-host-model'), rcEffort = $('#rc-host-effort');
  const rcCustomWrap = $('#rc-host-model-custom-wrap'), rcCustom = $('#rc-host-model-custom');
  if (rcHarness && typeof rcHarness.replaceChildren === 'function' && form?.elements?.harness?.options) {
    rcHarness.replaceChildren(...[...form.elements.harness.options].map(o => new Option(o.label || o.textContent || o.value, o.value)));
    rcHarness.value = form.elements.harness.value;
  }
  if (rcModel && typeof rcModel.replaceChildren === 'function' && form?.elements?.model_select?.options) {
    rcModel.replaceChildren(...[...form.elements.model_select.options].map(o => new Option(o.label || o.textContent || o.value, o.value)));
    rcModel.value = form.elements.model_select.value;
  }
  if (rcEffort && form?.elements?.effort) {
    rcEffort.disabled = !!form.elements.effort.disabled;
    rcEffort.value = form.elements.effort.value;
  }
  if (rcCustomWrap && rcCustom && form?.elements?.model_select) {
    const isCustom = form.elements.model_select.value === '__custom__';
    rcCustomWrap.hidden = !isCustom;
    rcCustom.disabled = !isCustom;
    rcCustom.value = form.elements.model_custom?.value || '';
  }
}
function syncSpawnTabs(showTabs) {
  const tabsEl = $('#spawn-tabs'), launchPanel = $('#spawn-panel-launch'), rcPanel = $('#spawn-panel-run-config');
  const tabLaunch = $('#spawn-tab-launch'), tabRc = $('#spawn-tab-run-config');
  if (!showTabs) spawnActiveTab = 'launch';
  if (tabsEl) tabsEl.hidden = !showTabs;
  const isRc = showTabs && spawnActiveTab === 'run-config';
  if (launchPanel) launchPanel.hidden = isRc;
  if (rcPanel) rcPanel.hidden = !isRc;
  if (typeof tabLaunch?.setAttribute === 'function') {
    tabLaunch.setAttribute('aria-selected', String(!isRc));
    tabLaunch.tabIndex = isRc ? -1 : 0;
  }
  if (typeof tabRc?.setAttribute === 'function') {
    tabRc.setAttribute('aria-selected', String(isRc));
    tabRc.tabIndex = isRc ? 0 : -1;
  }
  const customized = showTabs && !!buildRunConfigPayload();
  const badge = $('#spawn-run-config-badge'), resetBtn = $('#spawn-run-config-reset');
  if (badge) badge.hidden = !customized;
  if (resetBtn) resetBtn.hidden = !customized;
}
function switchSpawnTab(tab) {
  spawnActiveTab = tab === 'run-config' ? 'run-config' : 'launch';
  const form = $('#spawn-form');
  const isAiHead = form?.elements?.terminal_type?.value === 'agent' && !form?.elements?.terminal_type?.disabled && form?.elements?.skill?.value === 'aihead';
  syncSpawnTabs(!!isAiHead);
}
function updateRunConfigChrome() {
  const customized = !!buildRunConfigPayload();
  const badge = $('#spawn-run-config-badge'), resetBtn = $('#spawn-run-config-reset');
  if (badge) badge.hidden = !customized;
  if (resetBtn) resetBtn.hidden = !customized;
}
function renderRunConfigModels() {
  const container = $('#run-config-models');
  if (typeof document === 'undefined' || !runConfigState || typeof container?.replaceChildren !== 'function') return;
  container.replaceChildren();
  const form = $('#spawn-form');
  const enabledHarnesses = runConfigState.harnessOrder.filter(h => runConfigState.harnesses[h] !== false);
  for (const h of enabledHarnesses) {
    const entry = runConfigState.models[h];
    const card = document.createElement('div');
    card.className = 'run-config-harness-card';
    card.dataset.harness = h;

    const head = document.createElement('div');
    head.className = 'run-config-harness-head';
    head.append(text('strong', h));

    const unrLabel = document.createElement('label');
    unrLabel.className = 'check';
    const unrInput = document.createElement('input');
    unrInput.type = 'checkbox';
    unrInput.checked = entry.unrestricted;
    unrInput.setAttribute('aria-label', `${h} unrestricted models`);
    unrInput.onchange = () => {
      entry.unrestricted = unrInput.checked;
      renderRunConfigModels();
      updateLauncherModels({preserveSelection: true});
      updateRunConfigChrome();
    };
    unrLabel.append(unrInput, document.createTextNode(' Unrestricted'));
    head.append(unrLabel);
    card.append(head);

    const known = knownModelsForHarness(h);
    if (known.length) {
      const list = document.createElement('div');
      list.className = `run-config-model-list${entry.unrestricted ? ' is-unrestricted' : ''}`;
      for (const model of known) {
        const lbl = document.createElement('label');
        lbl.className = 'check';
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = entry.unrestricted ? true : entry.selected.has(model);
        cb.disabled = entry.unrestricted;
        cb.onchange = () => {
          if (cb.checked) entry.selected.add(model);
          else entry.selected.delete(model);
          updateLauncherModels({preserveSelection: true});
          updateRunConfigChrome();
        };
        lbl.append(cb, document.createTextNode(` ${model}`));
        list.append(lbl);
      }
      card.append(list);
    } else {
      card.append(text('p', 'No discovered models; add a custom model below or leave Unrestricted.', 'run-config-empty'));
    }

    const customRow = document.createElement('div');
    customRow.className = 'run-config-custom-row';
    const customInput = document.createElement('input');
    customInput.type = 'text';
    customInput.placeholder = `Add custom model for ${h}`;
    customInput.setAttribute('aria-label', `Add custom model for ${h}`);
    const addBtn = text('button', 'Add');
    addBtn.type = 'button';
    const addCustom = () => {
      const val = customInput.value.trim();
      if (!val) return;
      if (!knownModelsForHarness(h).includes(val)) entry.custom.push(val);
      entry.unrestricted = false;
      entry.selected.add(val);
      customInput.value = '';
      renderRunConfigModels();
      updateLauncherModels({preserveSelection: true});
      updateRunConfigChrome();
    };
    addBtn.onclick = addCustom;
    customInput.onkeydown = ev => { if (ev.key === 'Enter') { ev.preventDefault(); addCustom(); } };
    customRow.append(customInput, addBtn);
    card.append(customRow);
    container.append(card);
  }
  syncHostBindingMirror();
  void form;
}
function renderRunConfig() {
  if (typeof document === 'undefined' || !runConfigState) return;
  const skillsEl = $('#run-config-skills'), harnessesEl = $('#run-config-harnesses');
  if (typeof skillsEl?.replaceChildren !== 'function' || typeof harnessesEl?.replaceChildren !== 'function') return;
  const form = $('#spawn-form');
  const skillsHint = $('#run-config-skills-hint'), harnessesHint = $('#run-config-harnesses-hint');
  if (skillsHint) skillsHint.hidden = true;
  if (harnessesHint) harnessesHint.hidden = true;

  skillsEl.replaceChildren();
  for (const s of runConfigState.skillOrder) {
    const lbl = document.createElement('label');
    lbl.className = 'check';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = runConfigState.skills.has(s);
    cb.onchange = () => {
      if (!cb.checked && runConfigState.skills.size <= 1) {
        cb.checked = true;
        if (skillsHint) skillsHint.hidden = false;
        return;
      }
      if (skillsHint) skillsHint.hidden = true;
      if (cb.checked) runConfigState.skills.add(s);
      else runConfigState.skills.delete(s);
      updateRunConfigChrome();
    };
    lbl.append(cb, document.createTextNode(` ${s}`));
    skillsEl.append(lbl);
  }

  harnessesEl.replaceChildren();
  for (const h of runConfigState.harnessOrder) {
    const lbl = document.createElement('label');
    lbl.className = 'check';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = runConfigState.harnesses[h] !== false;
    cb.onchange = () => {
      const enabledCount = runConfigState.harnessOrder.filter(k => runConfigState.harnesses[k] !== false).length;
      if (!cb.checked && enabledCount <= 1) {
        cb.checked = true;
        if (harnessesHint) harnessesHint.hidden = false;
        return;
      }
      if (harnessesHint) harnessesHint.hidden = true;
      runConfigState.harnesses[h] = cb.checked;
      syncLauncherHarnessOptions(form, true);
      if (!cb.checked && form.elements.harness.value === h) form.elements.harness.value = '';
      updateLauncherEffort(form, form.elements.skill.value);
      updateLauncherModels({preserveSelection: true});
      renderRunConfigModels();
      updateRunConfigChrome();
    };
    lbl.append(cb, document.createTextNode(` ${h}`));
    harnessesEl.append(lbl);
  }

  renderRunConfigModels();
  updateRunConfigChrome();
}
$('#spawn-form').elements.harness.onchange=e=>{
  const form=e.target.form;
  setSpawnError('');
  const activeSkill = form.elements.terminal_type?.value === 'expert' ? '' : form.elements.skill.value;
  updateLauncherEffort(form, activeSkill);
  updateLauncherModels();
};
$('#spawn-expert-select')?.addEventListener('change', e => {
  setSpawnError('');
  applySelectedExpertDefaults(e.target.form);
});
$('#spawn-expert-manage')?.addEventListener('click', () => {
  $('#spawn-dialog').close();
  switchView('experts');
});
$('#spawn-form').elements.model_select.onchange=()=>{setSpawnError('');syncCustomModelInput();syncHostBindingMirror();};
$('#spawn-model-show-all')?.addEventListener('change', ()=>{setSpawnError('');updateLauncherModels({preserveSelection:true});});
$('#spawn-model-refresh')?.addEventListener('click', async ()=>{
  const form=$('#spawn-form');
  const activeSkill=form.elements.terminal_type?.value === 'expert' ? '' : form.elements.skill.value;
  const harness=effectiveLauncherHarness(form, activeSkill);
  const statusEl=$('#spawn-model-status');
  const btn=$('#spawn-model-refresh');
  if (!harness) {
    if (statusEl) { statusEl.textContent='Select a harness first.'; statusEl.hidden=false; }
    return;
  }
  if (btn) btn.disabled=true;
  if (statusEl) { statusEl.textContent=`Refreshing ${harness} models…`; statusEl.hidden=false; }
  try {
    const res=await api('/api/settings/discover-models', 'POST', {harness});
    const entry=res?.results?.[harness] || res || {};
    const discovered=[
      ...(Array.isArray(entry.herdr_models) ? entry.herdr_models : []),
      ...(Array.isArray(entry.native_models) ? entry.native_models : []),
    ];
    if (!state.aihead) state.aihead={};
    if (!state.aihead.known_harness_models) state.aihead.known_harness_models={};
    if (discovered.length) {
      const merged=[];
      const seen=new Set();
      for (const m of [...normalizeModelList(state.aihead.known_harness_models[harness]), ...normalizeModelList(discovered)]) {
        if (!seen.has(m)) { seen.add(m); merged.push(m); }
      }
      state.aihead.known_harness_models[harness]=merged;
    }
    const liveCount=entry.live_count ?? 0;
    const st=entry.status || (liveCount > 0 ? 'ok' : 'catalog_fallback');
    if (statusEl) {
      if (st === 'error') statusEl.textContent=`Refresh failed for ${harness}: ${entry.error || 'probe error'}.`;
      else if (st === 'catalog_fallback') statusEl.textContent=`Refreshed ${harness}: catalog fallback (0 live models).`;
      else statusEl.textContent=`Refreshed ${harness}: ${liveCount} live model(s).`;
      statusEl.hidden=false;
    }
    updateLauncherModels({preserveSelection:true});
    if (activeSkill === 'aihead' && typeof renderRunConfigModels === 'function') renderRunConfigModels();
  } catch (err) {
    if (statusEl) { statusEl.textContent=`Refresh failed: ${err?.message || 'error'}`; statusEl.hidden=false; }
  } finally {
    if (btn) btn.disabled=false;
  }
});
$('#spawn-form').elements.model_custom.addEventListener('input', syncHostBindingMirror);
$('#spawn-form').elements.effort.addEventListener('change', syncHostBindingMirror);
$('#spawn-tab-launch')?.addEventListener('click', () => switchSpawnTab('launch'));
$('#spawn-tab-run-config')?.addEventListener('click', () => switchSpawnTab('run-config'));
$('#spawn-tabs')?.addEventListener('keydown', e => {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
  e.preventDefault();
  const next = (e.key === 'Home' || e.key === 'ArrowLeft') && spawnActiveTab === 'run-config' ? 'launch'
    : (e.key === 'End' || e.key === 'ArrowRight') && spawnActiveTab === 'launch' ? 'run-config'
    : (e.key === 'Home' ? 'launch' : 'run-config');
  switchSpawnTab(next);
  $(`#spawn-tab-${next}`)?.focus();
});
$('#spawn-run-config-reset')?.addEventListener('click', () => {
  runConfigState = null;
  updateLauncher();
});
$('#rc-host-harness')?.addEventListener('change', e => {
  const form = $('#spawn-form');
  form.elements.harness.value = e.target.value;
  form.elements.harness.onchange({target: form.elements.harness});
});
$('#rc-host-model')?.addEventListener('change', e => {
  const form = $('#spawn-form');
  form.elements.model_select.value = e.target.value;
  form.elements.model_select.onchange();
});
$('#rc-host-model-custom')?.addEventListener('input', e => {
  const form = $('#spawn-form');
  form.elements.model_custom.value = e.target.value;
});
$('#rc-host-effort')?.addEventListener('change', e => {
  const form = $('#spawn-form');
  form.elements.effort.value = e.target.value;
});
$('#spawn-form').elements.cwd.addEventListener('input', suggestSessionName);
$('#spawn-form').elements.cwd.addEventListener('change', suggestSessionName);
$('#spawn-form').elements.name.addEventListener('input', e=>{spawnNameManual=e.currentTarget.value.trim().length>0;});
$('#spawn-form').onsubmit=async e=>{
  e.preventDefault();
  const form=e.currentTarget, type=form.elements.terminal_type, submit=$('#spawn-submit');
  const command=type.disabled, agent=type.value==='agent'&&!command, expert=type.value==='expert'&&!command;
  if((!command&&!type.value) || submit.disabled) return;
  const skill=agent ? form.elements.skill.value : '';
  setSpawnError('');
  submit.disabled=true;
  const prevLabel=submit.textContent;
  submit.textContent='Launching...';
  try {
    let result;
    if(expert) {
      const expertId = String(form.elements.expert?.value || '').trim();
      if (!expertId) throw new Error('Choose an expert to launch.');
      const exp = (state.experts || []).find(item => item.id === expertId) || null;
      const data = {};
      const cwd = form.elements.cwd.value.trim();
      if (cwd) data.cwd = cwd;
      const name = form.elements.name.value.trim();
      if (name) data.name = name;
      const harness = form.elements.harness.value.trim();
      if (harness) data.harness = harness;
      const selectedModel = form.elements.model_select.value === '__custom__'
        ? form.elements.model_custom.value.trim()
        : form.elements.model_select.value;
      if (selectedModel) data.model = selectedModel;
      else if (exp?.model) data.model = '';
      const effortVal = !form.elements.effort.disabled ? form.elements.effort.value : '';
      if (effortVal) data.effort = effortVal;
      else if (exp?.effort) data.effort = '';
      const task = String(form.elements.expert_task?.value || '').trim();
      if (task) data.task = task;
      result = await api(`/api/experts/${encodeURIComponent(expertId)}/launch`, 'POST', data);
    } else if(!agent) {
      const raw=command ? form.elements.argv.value.trim() : '';
      const lines=raw?raw.split('\n').map(s=>s.trim()).filter(Boolean):[];
      const data={keep:command && form.elements.keep.checked};
      if(lines.length===1 && /\s/.test(lines[0])) data.line=lines[0];
      else data.argv=lines;
      const cwd=form.elements.cwd.value.trim();
      if(cwd) data.cwd=cwd;
      const name=command ? form.elements.name.value : launcherSessionName('shell', data.cwd);
      if(name) data.name=name;
      result=await api('/api/terminals','POST',data);
    } else {
      const data={};
      for(const key of ['cwd','name','harness','effort']) {
        const value=key==='cwd'?form.elements[key].value.trim():form.elements[key].value;
        if(!form.elements[key].disabled && value) data[key]=value;
      }
      const selectedModel=form.elements.model_select.value==='__custom__'?form.elements.model_custom.value.trim():form.elements.model_select.value;
      if(selectedModel) data.model=selectedModel;
      if(!skill) {
        result=await api('/api/agents/launch','POST',data);
      } else if(skill==='aihead') {
        data.kind=data.harness;delete data.harness;
        if(form.elements.intent.value) data.task=form.elements.intent.value;
        data.automode=form.elements.automode.checked;
        data.use_merge_requests=form.elements.use_merge_requests.checked;
        const runConfig=typeof buildRunConfigPayload==='function' ? buildRunConfigPayload() : null;
        if(runConfig) data.run_config=runConfig;
        result=await api('/api/aihead/ensure','POST',data);
      } else {
        data.skill=skill;
        data.intent=form.elements.intent.value;
        data.allow_standalone=form.elements.allow_standalone.checked;
        result=await api('/api/workflows/launch','POST',data);
      }
    }
    $('#spawn-dialog').close();
    await refreshFleet();
    if(result.address||result.terminal?.address) openTerminal(result.address||result.terminal.address);
    else notice(result.reason||result.state||'Launch did not return a terminal address');
  } catch(error) {
    setSpawnError(error.message);
    notice(error.message);
  } finally {
    submit.disabled=false;
    submit.textContent=prevLabel;
  }
};
async function templates() {
  const select = $('#spawn-form')?.elements?.template;
  if (!select) return;
  const gen = connectionGeneration;
  try {
    const data = await api('/api/templates');
    if (gen !== connectionGeneration) return;
    const entries = data.templates || [];
    select.replaceChildren(new Option('Custom command', ''));
    for (const t of Array.isArray(entries) ? entries : Object.values(entries)) {
      const name = typeof t === 'string' ? t : t.name;
      if (!name) continue;
      const option = new Option(name, name);
      option.dataset.argv = JSON.stringify(t.argv || []);
      select.add(option);
    }
  } catch {}
}
$('#spawn-form').elements.template.onchange=e=>{try {const argv=JSON.parse(e.target.selectedOptions[0].dataset.argv||'[]');if(argv.length) e.target.form.elements.argv.value=argv.join('\n');} catch {}};

async function loadDevices() {
  const data=await api('/api/auth/devices');
  const totpStatus=$('#totp-status');
  if(totpStatus) totpStatus.replaceChildren(text('span',data.totp_enabled?'Bitwarden / TOTP Enabled':'Not Configured - run: aihead cockpit auth setup-totp',`chip ${data.totp_enabled?'good':'warning'}`));
  const list=$('#devices-list'); if(!list) return; list.replaceChildren();
  const date=value=>value==null?'Never':new Date(value).toLocaleString();
  for(const device of data.devices||[]) {
    const row=document.createElement('div'); row.className='device-row';
    const info=document.createElement('div'); info.append(text('strong',device.name),text('small',`Created: ${date(device.created_ms)} · Last used: ${date(device.last_used_ms)} · Expires: ${date(device.expires_ms)}`));
    const revoke=text('button','Revoke'); revoke.type='button'; revoke.setAttribute('aria-label',`Revoke ${device.name}`);
    revoke.onclick=action(async()=>{await api(`/api/auth/devices/${encodeURIComponent(device.id)}`,'DELETE');await loadDevices();});
    row.append(info,revoke); list.append(row);
  }
  if(!list.children.length) list.append(text('p','No paired devices.'));
}
$('#pair-code-generate').onclick=action(async()=>{const result=await api('/api/auth/pair-code','POST',{});const node=$('#pair-code');node.textContent=`Pairing code: ${result.code} (expires in 5 minutes)`;node.hidden=false;});
$('#auth-logout').onclick=action(async()=>{if(settingsController.isDirty() && !confirm('You have unsaved settings changes. Sign out and discard them?')) return;await api('/api/auth/logout','POST',{});location.reload();});

function display(value) { return value == null ? '—' : typeof value === 'object' ? Object.entries(value).map(([k,v])=>`${k}: ${display(v)}`).join(', ') : String(value); }
function table(container, headers, rows) { const wrap=document.createElement('div'); wrap.className='table-wrap'; const t=document.createElement('table'), head=document.createElement('thead'), hr=document.createElement('tr'), body=document.createElement('tbody'); for(const h of headers) hr.append(text('th',h)); head.append(hr); for(const values of rows) { const row=document.createElement('tr'); for(const v of values) row.append(text('td',display(v))); body.append(row); } t.append(head,body);wrap.append(t);container.append(wrap); }
function renderModels(data) { const node=$('#models'); const core=data.harness_models||data.available_models?.core||data.available_models?.herdr||{}; if(node) { node.replaceChildren(text('h4','Models & ratings')); for(const [name, models] of Object.entries(core)) { const count=Array.isArray(models)?models.length:Object.keys(models||{}).length; node.append(text('span',`${name}: ${count} models`,'chip')); } node.append(text('p',`Ratings: ${data.ratings_count ?? 0} · Disabled: ${(data.disabled_harnesses||[]).join(', ') || 'none'}`)); const unrated=data.unrated_models||[]; if(Object.keys(unrated).length) node.append(text('p',`Unrated models: ${display(unrated)}`,'warning')); } const list=$('#model-options'); if(list) { list.replaceChildren(); for(const [h,models] of Object.entries(core)) for(const m of Array.isArray(models)?models:Object.keys(models||{})) { const model=typeof m==='string'?m:m.model||m.id; if(model) { list.append(new Option(model,model),new Option(`${h}:${model}`,`${h}:${model}`)); } } } }
async function populateHarnesses() { const catalog=await api('/api/catalog'); state.harnesses=catalog.core_capabilities?.harnesses||{}; const names=Object.keys(state.harnesses); for(const select of $$('.harness-options')) { const old=select.value; select.replaceChildren(new Option('Default','')); for(const name of names) select.add(new Option(name,name)); select.value=old; } if(typeof populateQuickHarnessSelect==='function') populateQuickHarnessSelect(); }
async function loadAihead() { try {const data=await api('/api/aihead');state.aihead=data;state.models=data.harness_models||data.available_models?.core||data.available_models?.herdr||{};const panel=$('#aihead-status');if(panel) { panel.replaceChildren(text('span',data.running?'Running':'Stopped',`chip ${data.running?'good':''}`)); const address=data.terminal ? addr(data.terminal) : ''; if(address) { const b=text('button',`Open terminal ${label(data.terminal)}`); b.title=address;b.type='button';b.onclick=()=>openTerminal(address);panel.append(b); } panel.append(text('p',`Binding: ${display(data.binding)} · Autonomy: ${display(data.autonomy)}`)); } renderModels(data);const settingsForm=$('#settings-form');if(settingsForm?.elements) { if(settingsForm.elements.automode) settingsForm.elements.automode.checked=!!data.automode; if(settingsForm.elements.routing_profile) settingsForm.elements.routing_profile.value=data.routing_profile||'balanced'; } const list=$('#inspectors');if(list) { list.replaceChildren();for(const t of data.inspectors||[]) {const b=text('button',label(t));b.onclick=()=>{ $('#reply-target').value=t.parent?.address||t.parent||addr(t);openTerminal(addr(t));};list.append(b);} if(!(data.inspectors||[]).length) list.append(text('p','No active inspectors.')); } } catch(e){notice(e.message);} }
$('#ensure-form').onsubmit=action(async e=>{e.preventDefault();const data=fields(e.currentTarget);data.automode=e.currentTarget.elements.automode.checked;const result=await api('/api/aihead/ensure','POST',data);notice(`AiHead: ${result.state || 'ready'} (${result.address || 'unknown address'})`);await refreshFleet();await loadAihead();});
$('#objective-form').onsubmit=action(async e=>{e.preventDefault();await api('/api/aihead/send','POST',{text:$('#objective').value,force:$('#objective-force').checked});$('#objective').value='';notice('Directive sent.');});
$('#settings-form').onsubmit=action(async e=>{e.preventDefault();await api('/api/aihead/settings','PATCH',{automode:e.currentTarget.elements.automode.checked,routing_profile:e.currentTarget.elements.routing_profile.value});notice('Settings saved.');await loadAihead();});
function renderProposal(result) { const node=$('#proposal-result'); node.replaceChildren(); const gating=result.gating||result; if(typeof gating.valid==='boolean') node.append(text('span',gating.valid?'Valid':'Invalid',`chip ${gating.valid?'good':'warning'}`)); if(result.roles?.length) table(node,['Role','Harness','Model','Effort','Source'],result.roles.map(r=>[r.role,r.harness,r.model,r.effort,r.source])); for(const [title,items] of [['Deviations',result.deviations],['Errors',gating.errors],['Advisories',gating.advisories]]) if(items?.length) {node.append(text('h4',title));const list=document.createElement('ul');for(const item of items) list.append(text('li',display(item)));node.append(list);} }
for(const [id,url] of [['proposal-submit','/api/proposal'],['route-submit','/api/route/validate']]) $(`#${id}`).onclick=action(async()=>{const override=$('#proposal-input').value.trim(); const plan={workflow:$('#proposal-workflow').value,worker_mode:$('#proposal-mode').value}; for(const role of ['scout','architect','reviewer']) {const value=$(`#proposal-${role}`).value.trim();if(value) plan[role]=value;} const reason=$('#proposal-reason').value.trim(), reasons={}; if(reason) for(const key of ['workflow','worker_mode','scout','architect','reviewer']) reasons[key]=reason; const payload=override?JSON.parse(override):id==='proposal-submit'?{plan,planning_only:plan.workflow==='council',trivial:plan.workflow==='direct',reasons}:plan; renderProposal(await api(url,'POST',payload));});
$('#reply-form').onsubmit=action(async e=>{e.preventDefault();await api(`${path($('#reply-target').value)}/send`,'POST',{text:$('#reply-text').value,force:false});$('#reply-text').value='';notice('Reply sent.');});

async function loadSkills() {
  try {
    const [skills, catalog] = await Promise.all([api('/api/skills'), api('/api/catalog')]);
    const allSkills = skills.skills || [];
    state.skills = allSkills;
    const canonical = allSkills.filter(item => (typeof item === 'string' ? true : item.source !== 'third_party'));
    const thirdParty = allSkills.filter(item => typeof item === 'object' && item && item.source === 'third_party');
    const buttons = $('#skill-buttons');
    if (buttons) {
      buttons.replaceChildren();
      for (const item of canonical) {
        const name = typeof item === 'string' ? item : item.name;
        const b = text('button', `/${name}`);
        b.title = item.description || '';
        b.onclick = () => { state.skill = name; loadSkillDetail(); };
        buttons.append(b);
      }
    }
    renderThirdPartySkills(thirdParty);
    const harnesses = catalog.core_capabilities?.harnesses || {};
    const select = $('#skill-harness');
    const previous = select ? select.value : '';
    if (select) select.replaceChildren(new Option('None', ''));
    for (const name of Object.keys(harnesses)) {
      if (select) select.add(new Option(name, name));
    }
    if (select) select.value = previous;
    await loadSkillDetail();
  } catch (e) {
    notice(e.message);
  }
}

const thirdPartyFilter = { query: '', tag: '' };
let thirdPartyCache = [];

function setSkillsTab(tab) {
  const target = tab === 'third-party' ? 'third-party' : 'builtin';
  $$('[data-skills-tab]').forEach(btn => {
    const active = btn.dataset.skillsTab === target;
    btn.setAttribute('aria-selected', String(active));
    btn.tabIndex = active ? 0 : -1;
  });
  const builtinPanel = $('#skills-panel-builtin');
  const thirdPartyPanel = $('#skills-panel-third-party');
  if (builtinPanel) builtinPanel.hidden = target !== 'builtin';
  if (thirdPartyPanel) thirdPartyPanel.hidden = target !== 'third-party';
}

(function wireSkillsTabs() {
  const tabs = $$('[data-skills-tab]');
  if (!tabs.length) return;
  tabs.forEach((btn, idx) => {
    btn.onclick = () => setSkillsTab(btn.dataset.skillsTab);
    btn.onkeydown = e => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const next = tabs[(idx + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length];
      next.focus();
      setSkillsTab(next.dataset.skillsTab);
    };
  });
})();

function renderThirdPartySkills(items) {
  if (Array.isArray(items)) thirdPartyCache = items;
  const sourceItems = thirdPartyCache;
  const countBadge = $('#third-party-skills-count');
  if (countBadge) countBadge.textContent = String(sourceItems.length);
  const host = $('#third-party-skills-list');
  const tagsHost = $('#third-party-skills-tags');
  if (!host) return;
  if (tagsHost) {
    const allTags = [...new Set(sourceItems.flatMap(i => i.tags || []))].sort((a, b) => a.localeCompare(b));
    tagsHost.replaceChildren();
    if (allTags.length) {
      const allBtn = text('button', 'All', `chip ${!thirdPartyFilter.tag ? 'active' : ''}`);
      allBtn.type = 'button';
      allBtn.onclick = () => { thirdPartyFilter.tag = ''; renderThirdPartySkills(); };
      tagsHost.append(allBtn);
      for (const tag of allTags) {
        const b = text('button', tag, `chip ${thirdPartyFilter.tag === tag ? 'active' : ''}`);
        b.type = 'button';
        b.onclick = () => { thirdPartyFilter.tag = thirdPartyFilter.tag === tag ? '' : tag; renderThirdPartySkills(); };
        tagsHost.append(b);
      }
    }
  }
  const q = thirdPartyFilter.query.trim().toLowerCase();
  const filtered = sourceItems.filter(item => {
    if (thirdPartyFilter.tag && !(item.tags || []).includes(thirdPartyFilter.tag)) return false;
    if (!q) return true;
    const hay = [item.name, item.description, item.origin, ...(item.tags || [])].filter(Boolean).join(' ').toLowerCase();
    return hay.includes(q);
  });
  host.replaceChildren();
  if (!sourceItems.length) {
    host.append(text('p', 'No third-party skills installed yet.', 'muted'));
    return;
  }
  if (!filtered.length) {
    host.append(text('p', 'No skills match the current filter.', 'muted'));
    return;
  }
  for (const item of filtered) {
    const row = document.createElement('div');
    row.className = 'third-party-skill-row';
    const info = document.createElement('div');
    info.className = 'third-party-skill-info';
    const head = document.createElement('div');
    head.className = 'third-party-skill-head';
    head.append(text('strong', `/${item.name}`));
    head.append(text('span', item.enabled ? 'Enabled' : 'Disabled', `chip ${item.enabled ? 'good' : 'warning'}`));
    if (item.origin) head.append(text('span', item.origin, 'chip'));
    if (item.commit) {
      const c = text('span', `@${String(item.commit).slice(0, 7)}`, 'chip skill-hash');
      c.title = `Pinned commit: ${item.commit}`;
      head.append(c);
    } else if (item.sha256) {
      const h = text('span', `sha256:${String(item.sha256).slice(0, 8)}`, 'chip skill-hash');
      h.title = `SHA-256: ${item.sha256}`;
      head.append(h);
    }
    for (const tag of item.tags || []) head.append(text('span', tag, 'chip'));
    info.append(head);
    if (item.description) info.append(text('p', item.description, 'muted'));
    const actions = document.createElement('div');
    actions.className = 'button-row';
    const previewBtn = text('button', 'Preview');
    previewBtn.type = 'button';
    previewBtn.onclick = () => { state.skill = item.name; setSkillsTab('builtin'); loadSkillDetail(); };
    const canSync = item.origin === 'git' || item.origin === 'local' || (item.origin === 'archive' && Boolean(item.origin_path));
    if (canSync) {
      const syncBtn = text('button', 'Sync');
      syncBtn.type = 'button';
      syncBtn.onclick = action(async () => {
        await api(`/api/skills/${encodeURIComponent(item.name)}/sync`, 'POST', {});
        notice(`Skill /${item.name} synced.`);
        await loadSkills();
      });
      actions.append(syncBtn);
    }
    const toggleBtn = text('button', item.enabled ? 'Disable' : 'Enable');
    toggleBtn.type = 'button';
    toggleBtn.onclick = action(async () => {
      await api(`/api/skills/${encodeURIComponent(item.name)}`, 'PATCH', { enabled: !item.enabled });
      notice(`Skill /${item.name} ${item.enabled ? 'disabled' : 'enabled'}.`);
      await loadSkills();
    });
    const delBtn = text('button', 'Delete');
    delBtn.type = 'button';
    delBtn.onclick = action(async () => {
      if (!await confirmDeletion(`Delete third-party skill "/${item.name}"? This cannot be undone.`)) return;
      await api(`/api/skills/${encodeURIComponent(item.name)}`, 'DELETE');
      notice(`Skill /${item.name} deleted.`);
      if (state.skill === item.name) state.skill = 'aihead';
      await loadSkills();
    });
    actions.append(previewBtn, toggleBtn, delBtn);
    row.append(info, actions);
    host.append(row);
  }
}

(function wireThirdPartySkillsForm() {
  const toggle = $('#skill-install-toggle');
  const form = $('#skill-install-form');
  const cancel = $('#skill-install-cancel');
  const statusEl = $('#skill-install-status');
  const inlineFields = $('#skill-install-inline-fields');
  const localFields = $('#skill-install-local-fields');
  const gitFields = $('#skill-install-git-fields');
  const archiveFields = $('#skill-install-archive-fields');
  const searchInput = $('#third-party-skills-search');
  if (searchInput) {
    searchInput.oninput = () => {
      thirdPartyFilter.query = searchInput.value || '';
      renderThirdPartySkills();
    };
  }
  if (!toggle || !form) return;
  const syncMode = () => {
    const mode = form.querySelector('input[name="skill-install-mode"]:checked')?.value || 'inline';
    if (inlineFields) inlineFields.hidden = mode !== 'inline';
    if (localFields) localFields.hidden = mode !== 'local';
    if (gitFields) gitFields.hidden = mode !== 'git';
    if (archiveFields) archiveFields.hidden = mode !== 'archive';
  };
  toggle.onclick = () => { form.hidden = !form.hidden; syncMode(); };
  if (cancel) cancel.onclick = () => { form.hidden = true; if (statusEl) statusEl.textContent = ''; };
  form.querySelectorAll('input[name="skill-install-mode"]').forEach(r => { r.onchange = syncMode; });
  form.onsubmit = action(async e => {
    e.preventDefault();
    const mode = form.querySelector('input[name="skill-install-mode"]:checked')?.value || 'inline';
    const name = ($('#skill-install-name')?.value || '').trim();
    const tagsRaw = ($('#skill-install-tags')?.value || '').trim();
    const tags = tagsRaw ? tagsRaw.split(',').map(t => t.trim()).filter(Boolean) : [];
    let payload;
    if (mode === 'local') {
      payload = { mode: 'local', name: name || undefined, path: ($('#skill-install-path')?.value || '').trim(), tags };
    } else if (mode === 'git') {
      payload = {
        mode: 'git',
        name: name || undefined,
        url: ($('#skill-install-git-url')?.value || '').trim(),
        ref: ($('#skill-install-git-ref')?.value || '').trim() || undefined,
        subdir: ($('#skill-install-git-subdir')?.value || '').trim() || undefined,
        tags,
      };
    } else if (mode === 'archive') {
      payload = {
        mode: 'archive',
        name: name || undefined,
        archive_path: ($('#skill-install-archive-path')?.value || '').trim(),
        tags,
      };
    } else {
      payload = { mode: 'inline', name, description: ($('#skill-install-desc')?.value || '').trim(), content: $('#skill-install-content')?.value || '', tags };
    }
    if (statusEl) statusEl.textContent = 'Installing...';
    try {
      const created = await api('/api/skills', 'POST', payload);
      if (statusEl) statusEl.textContent = `Installed /${created.name}`;
      form.reset();
      syncMode();
      form.hidden = true;
      state.skill = created.name;
      await loadSkills();
      notice(`Installed third-party skill /${created.name}.`);
    } catch (err) {
      if (statusEl) statusEl.textContent = err.message || 'Install failed.';
      throw err;
    }
  });
})();
function renderTerminalSkillWarning(data) {
  const missingByHarness = data?.missing_skills || {};
  const harnesses = Object.keys(missingByHarness);
  let dismissed = false;
  try {
    dismissed = typeof localStorage !== 'undefined'
      && localStorage.getItem('cockpit.terminalSkillsWarningDismissed') === 'true';
  } catch { /* Storage may be unavailable. */ }
  const missingSkills = [...new Set(
    Object.values(missingByHarness)
      .flatMap(list => Array.isArray(list) ? list : [])
      .map(s => String(s || '').trim())
      .filter(Boolean)
  )];
  const skillList = missingSkills.length ? ` (${missingSkills.join(', ')})` : '';
  const verb = missingSkills.length === 1 ? 'skill is' : 'skills are';
  const shouldShow = harnesses.length > 0 && !dismissed;
  $('#terminal-skills-message').textContent = shouldShow
    ? `AiHead ${verb} missing on the host${skillList} for ${harnesses.join(', ')}.` : '';
  $('#terminal-skills-warning').hidden = !shouldShow;
  requestAnimationFrame(()=>state.views.forEach(view=>view.resize()));
}
let terminalSkillCheck;
function refreshTerminalSkillWarning() {
  terminalSkillCheck ??= api('/api/host/capabilities?refresh=true')
    .then(renderTerminalSkillWarning)
    .catch(()=>renderTerminalSkillWarning(null))
    .finally(()=>{ terminalSkillCheck = null; });
}
$('#terminal-skills-install').onclick = () => {
  switchView('skills');
  const button = $('#host-sync-skills');
  button.scrollIntoView({block: 'center'});
  button.focus({preventScroll: true});
};
$('#terminal-skills-dismiss')?.addEventListener('click', () => {
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem('cockpit.terminalSkillsWarningDismissed', 'true');
    }
  } catch { /* Storage may be unavailable. */ }
  const warn = $('#terminal-skills-warning');
  if (warn) warn.hidden = true;
  const msg = $('#terminal-skills-message');
  if (msg) msg.textContent = '';
  requestAnimationFrame(()=>state.views.forEach(view=>view.resize()));
});
function renderHostCapabilities(data) {
  const box = $('#host-capabilities'); if (!box) return;
  box.replaceChildren();
  box.append(text('p', `Host: ${data.hostname || 'unknown'} · HOME: ${data.home || '—'}`));
  const entries = Object.entries(data.harnesses || {});
  if (!entries.length) { box.append(text('p', 'No harnesses detected on host PATH.', 'warning')); return; }
  for (const [kind, pathVal] of entries) {
    const chip = text('span', `${kind}`, 'chip good');
    chip.title = pathVal;
    box.append(chip);
  }
}
async function loadHostCapabilities(refresh = false) {
  const statusEl = $('#host-sync-status');
  if (statusEl) statusEl.textContent = 'Probing host via hc...';
  const data = await api(`/api/host/capabilities?refresh=${refresh ? 'true' : 'false'}`);
  renderHostCapabilities(data);
  renderTerminalSkillWarning(data);
  if (statusEl) statusEl.textContent = `Detected ${data.detected_count ?? Object.keys(data.harnesses || {}).length} harness(es) on ${data.hostname || 'host'}.`;
}
$('#host-detect')?.addEventListener('click', action(() => loadHostCapabilities(true)));
$('#host-sync-skills')?.addEventListener('click', action(async () => {
  const btn = $('#host-sync-skills'), statusEl = $('#host-sync-status');
  btn.disabled = true;
  if (statusEl) statusEl.textContent = 'Installing canonical skills onto host via hc...';
  try {
    const res = await api('/api/host/skills/install', 'POST', {all_harnesses: !!$('#host-sync-all')?.checked});
    if (statusEl) statusEl.textContent = `Installed ${res.count} skill file(s) for ${(res.harnesses || []).join(', ')} on ${res.hostname || 'host'}.`;
    notice(`Synced ${res.count} skill files to ${res.hostname || 'host'}.`);
    await terminalSkillCheck;
    await loadHostCapabilities(true);
  } finally { btn.disabled = false; }
}));
$('#skills-manage-harnesses')?.addEventListener('click', () => {
  switchView('system', {subtab: 'harnesses'});
  const card = $('#host-harnesses-card');
  card?.scrollIntoView({block: 'start'});
  $('#host-harnesses-refresh')?.focus({preventScroll: true});
});
$('#host-wire-mcp')?.addEventListener('click', action(async () => {
  const btn = $('#host-wire-mcp'), statusEl = $('#host-sync-status');
  btn.disabled = true;
  if (statusEl) statusEl.textContent = 'Wiring harnesses to Cockpit MCP...';
  try {
    const res = await api('/api/mcp/wire', 'POST', {});
    const wired = (res.wired || []).map((w) => (typeof w === 'string' ? w : w.harness)).filter(Boolean);
    const errors = res.errors || [];
    if (errors.length) {
      const msg = `Wired ${wired.length} harness(es); ${errors.length} error(s).`;
      if (statusEl) statusEl.textContent = msg;
      notice(msg);
    } else {
      const msg = wired.length
        ? `Wired MCP for: ${wired.join(', ')}.`
        : `MCP wiring complete (${res.url || 'endpoint configured'}).`;
      if (statusEl) statusEl.textContent = msg;
      notice(msg);
    }
  } catch (err) {
    const msg = `Failed to wire harnesses to MCP: ${err?.message || err}`;
    if (statusEl) statusEl.textContent = msg;
    throw err;
  } finally { btn.disabled = false; }
}));

const hostHarnessesState = {
  data: null,
  jobs: new Map(),
  prevStatus: new Map(),
  syncTarget: null,
  pollTimer: null,
  polling: false,
};

function safeExternalUrl(raw) {
  if (!raw || typeof raw !== 'string') return null;
  try {
    const parsed = new URL(raw);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? parsed.href : null;
  } catch {
    return null;
  }
}

function confirmHarnessOperation(item, op) {
  const dialog = $('#harness-op-dialog');
  if (!dialog) return Promise.resolve(false);
  const verb = op === 'install' ? 'Install' : 'Update';
  const cmd = op === 'install' ? item.install_command : item.update_command;
  $('#harness-op-title').textContent = `${verb} ${item.label || item.kind} on host?`;
  $('#harness-op-desc').textContent = op === 'install'
    ? `This installs ${item.label || item.kind} (${item.kind}) onto the connected host machine.`
    : `This updates ${item.label || item.kind} (${item.kind}) on the connected host machine.`;
  $('#harness-op-command').textContent = cmd || '';
  const confirmBtn = $('#harness-op-confirm');
  if (confirmBtn) confirmBtn.textContent = `Confirm ${verb}`;
  dialog.returnValue = 'cancel';
  return new Promise(resolve => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), {once: true});
    dialog.showModal();
  });
}

function showHarnessSyncBanner(kind, labelName, hostname) {
  hostHarnessesState.syncTarget = {kind, label: labelName || kind, hostname: hostname || 'host'};
  const banner = $('#host-harness-sync-banner');
  const msg = $('#host-harness-sync-text');
  if (!banner || !msg) return;
  msg.textContent = `Installed ${hostHarnessesState.syncTarget.label} on ${hostHarnessesState.syncTarget.hostname}. Sync AiHead skills for ${kind} so slash workflows are ready.`;
  banner.hidden = false;
}

function hideHarnessSyncBanner() {
  hostHarnessesState.syncTarget = null;
  const banner = $('#host-harness-sync-banner');
  if (banner) banner.hidden = true;
}

function harnessJobStatusChip(job) {
  const statusMap = {
    running: [job.action === 'install' ? 'Installing...' : 'Updating...', 'chip working'],
    succeeded: ['Succeeded', 'chip good'],
    failed: ['Failed', 'chip danger-chip'],
    timed_out: ['Timed out', 'chip danger-chip'],
    cancelled: ['Cancelled', 'chip muted'],
  };
  const [labelText, cls] = statusMap[job.status] || [String(job.status || 'unknown'), 'chip muted'];
  return text('span', labelText, cls);
}

function renderHostHarnessLogs() {
  const details = $('#host-harness-logs');
  const list = $('#host-harness-logs-list');
  const summary = $('#host-harness-logs-summary');
  if (!details || !list || !summary) return;
  const jobs = [...hostHarnessesState.jobs.values()].sort((a, b) => (b.started_ms || 0) - (a.started_ms || 0));
  if (!jobs.length) {
    details.hidden = true;
    list.replaceChildren();
    return;
  }
  const runningCount = jobs.filter(j => j.status === 'running').length;
  summary.textContent = runningCount
    ? `Operation logs (${runningCount} running · ${jobs.length} total)`
    : `Operation logs (${jobs.length} recent)`;
  details.hidden = false;
  list.replaceChildren();
  for (const job of jobs.slice(0, 8)) {
    const entry = document.createElement('div');
    entry.className = 'harness-job-entry';
    const head = document.createElement('div');
    head.className = 'harness-job-head';
    const meta = document.createElement('div');
    meta.className = 'harness-job-meta';
    meta.append(
      harnessIcon(job.harness),
      text('strong', `${job.action === 'install' ? 'Install' : 'Update'} ${HARNESS_NAMES[job.harness] || job.harness}`),
      harnessJobStatusChip(job),
    );
    if (job.exit_code != null) meta.append(text('small', `exit ${job.exit_code}`));
    if (job.error) meta.append(text('small', job.error, 'warning'));
    const btns = document.createElement('div');
    btns.className = 'harness-actions';
    if (job.terminal_address) {
      const openBtn = text('button', 'Open live terminal');
      openBtn.type = 'button';
      openBtn.onclick = () => openTerminal(job.terminal_address);
      btns.append(openBtn);
    }
    if (job.status === 'running') {
      const cancelBtn = text('button', 'Cancel', 'danger');
      cancelBtn.type = 'button';
      cancelBtn.onclick = action(() => cancelHostHarnessJob(job.job_id));
      btns.append(cancelBtn);
    }
    head.append(meta, btns);
    entry.append(head);
    const pre = text('pre', job.log_tail || (job.status === 'running' ? 'Waiting for output...' : '(no output captured)'), 'reader harness-log-pre');
    entry.append(pre);
    list.append(entry);
  }
}

function renderHostHarnesses() {
  renderSystemRefreshButtons();
  const tbody = $('#host-harnesses-body');
  const metaEl = $('#host-harnesses-meta');
  const data = hostHarnessesState.data;
  if (!tbody || !data) return;
  if (metaEl) {
    const toolEntries = Object.entries(data.tools || {});
    const toolText = toolEntries.length
      ? ' · Tools: ' + toolEntries.map(([name, ok]) => `${name} ${ok ? '✓' : '✗'}`).join(', ')
      : '';
    metaEl.textContent = `Host: ${data.hostname || 'unknown'} · HOME: ${data.home || '—'}${toolText}`;
  }
  tbody.replaceChildren();
  const items = data.harnesses || [];
  if (!items.length) {
    const row = document.createElement('tr');
    const td = text('td', 'No catalog harnesses available.');
    td.colSpan = 5;
    row.append(td);
    tbody.append(row);
    return;
  }
  for (const item of items) {
    const tr = document.createElement('tr');
    const activeJob = item.active_job ? (hostHarnessesState.jobs.get(item.active_job.job_id) || item.active_job) : null;
    const lastJob = item.last_job ? (hostHarnessesState.jobs.get(item.last_job.job_id) || item.last_job) : null;
    const isRunning = activeJob && activeJob.status === 'running';

    const enabledTd = document.createElement('td');
    const isEnabled = settingsController.isHarnessEnabled(item.kind);
    const cfgChip = text('span', isEnabled ? 'Enabled' : 'Disabled', `chip ${isEnabled ? 'good' : 'muted'}`);
    cfgChip.title = 'Edit [models.harnesses] in Models > Enabled harnesses';
    enabledTd.append(cfgChip);

    const nameTd = document.createElement('td');
    const nameRow = document.createElement('div');
    nameRow.className = 'harness-name-cell';
    nameRow.append(harnessIcon(item.kind), text('strong', item.label || item.kind), text('code', item.kind));
    nameTd.append(nameRow);
    if (item.notes) nameTd.append(text('small', item.notes, 'harness-note'));

    const statusTd = document.createElement('td');
    if (isRunning) {
      statusTd.append(harnessJobStatusChip(activeJob));
    } else if (item.installed) {
      statusTd.append(text('span', 'Installed', 'chip good'));
    } else {
      statusTd.append(text('span', 'Not installed', 'chip muted'));
    }
    if (!isRunning && lastJob && ['failed', 'timed_out', 'cancelled'].includes(lastJob.status)) {
      statusTd.append(harnessJobStatusChip(lastJob));
    }
    if (item.installed && Array.isArray(item.missing_skills) && item.missing_skills.length) {
      const missChip = text('span', `${item.missing_skills.length} skill(s) missing`, 'chip');
      missChip.title = `Missing skills: ${item.missing_skills.join(', ')}`;
      statusTd.append(missChip);
    }

    const versionTd = document.createElement('td');
    const verEl = text('span', item.version || (item.installed ? 'Installed (version unknown)' : '—'), 'harness-version');
    if (item.path) verEl.title = item.path;
    versionTd.append(verEl);
    if (item.path) {
      const pathEl = text('small', item.path, 'harness-path');
      pathEl.title = item.path;
      versionTd.append(pathEl);
    }

    const actionsTd = document.createElement('td');
    const actions = document.createElement('div');
    actions.className = 'harness-actions';
    if (isRunning) {
      if (activeJob.terminal_address) {
        const openBtn = text('button', 'Open live terminal', 'primary');
        openBtn.type = 'button';
        openBtn.setAttribute('aria-label', `Open live terminal for ${item.label || item.kind}`);
        openBtn.onclick = () => openTerminal(activeJob.terminal_address);
        actions.append(openBtn);
      }
      const cancelBtn = text('button', 'Cancel', 'danger');
      cancelBtn.type = 'button';
      cancelBtn.setAttribute('aria-label', `Cancel ${activeJob.action} for ${item.label || item.kind}`);
      cancelBtn.onclick = action(() => cancelHostHarnessJob(activeJob.job_id));
      actions.append(cancelBtn);
    } else if (item.installed) {
      const updateBtn = text('button', 'Update');
      updateBtn.type = 'button';
      updateBtn.setAttribute('aria-label', `Update ${item.label || item.kind}`);
      const missingPrereqs = item.missing_update_prerequisites || [];
      if (!item.can_update) {
        updateBtn.disabled = true;
        updateBtn.title = 'Automated update is not available for this harness.';
      } else if (missingPrereqs.length) {
        updateBtn.disabled = true;
        updateBtn.title = `Missing host prerequisite(s): ${missingPrereqs.join(', ')}`;
      } else {
        updateBtn.title = item.update_command || 'Update harness on host';
        updateBtn.onclick = action(() => runHostHarnessOperation(item, 'update'));
      }
      actions.append(updateBtn);
    } else if (item.manual_only_install || !item.can_install) {
      const manual = document.createElement('span');
      manual.className = 'harness-manual';
      manual.append(document.createTextNode('Manual install only'));
      const href = safeExternalUrl(item.manual_url);
      if (href) {
        const link = document.createElement('a');
        link.href = href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = 'Docs';
        manual.append(link);
      }
      actions.append(manual);
    } else {
      const installBtn = text('button', 'Install', 'primary');
      installBtn.type = 'button';
      installBtn.setAttribute('aria-label', `Install ${item.label || item.kind}`);
      const missingPrereqs = item.missing_install_prerequisites || [];
      if (missingPrereqs.length) {
        installBtn.disabled = true;
        installBtn.title = `Missing host prerequisite(s): ${missingPrereqs.join(', ')}`;
      } else {
        installBtn.title = item.install_command || 'Install harness on host';
        installBtn.onclick = action(() => runHostHarnessOperation(item, 'install'));
      }
      actions.append(installBtn);
    }
    const refJob = activeJob || lastJob;
    if (refJob) {
      const logsBtn = text('button', 'Logs');
      logsBtn.type = 'button';
      logsBtn.setAttribute('aria-label', `Show logs for ${item.label || item.kind}`);
      logsBtn.onclick = action(async () => {
        const fresh = await api(`/api/host/harnesses/jobs/${encodeURIComponent(refJob.job_id)}`);
        hostHarnessesState.jobs.set(fresh.job_id, fresh);
        renderHostHarnessLogs();
        const details = $('#host-harness-logs');
        if (details) {
          details.hidden = false;
          details.open = true;
          details.scrollIntoView({block: 'nearest'});
        }
      });
      actions.append(logsBtn);
    }
    actionsTd.append(actions);
    tr.append(enabledTd, nameTd, statusTd, versionTd, actionsTd);
    tbody.append(tr);
  }
  renderHostHarnessLogs();
}

function scheduleHostHarnessPoll() {
  const hasRunning = [...hostHarnessesState.jobs.values()].some(j => j.status === 'running');
  if (!hasRunning) {
    if (hostHarnessesState.pollTimer) {
      clearTimeout(hostHarnessesState.pollTimer);
      hostHarnessesState.pollTimer = null;
    }
    return;
  }
  if (hostHarnessesState.pollTimer) return;
  hostHarnessesState.pollTimer = setTimeout(() => {
    hostHarnessesState.pollTimer = null;
    pollRunningHarnessJobs().catch(() => {});
  }, 1500);
}

async function pollRunningHarnessJobs() {
  if (hostHarnessesState.polling) return;
  hostHarnessesState.polling = true;
  let anyCompleted = false;
  const newlyInstalled = [];
  try {
    const running = [...hostHarnessesState.jobs.values()].filter(j => j.status === 'running');
    for (const job of running) {
      try {
        const fresh = await api(`/api/host/harnesses/jobs/${encodeURIComponent(job.job_id)}`);
        const prev = hostHarnessesState.prevStatus.get(fresh.job_id);
        hostHarnessesState.jobs.set(fresh.job_id, fresh);
        hostHarnessesState.prevStatus.set(fresh.job_id, fresh.status);
        if (fresh.status !== 'running') {
          anyCompleted = true;
          if (prev === 'running' && fresh.action === 'install' && fresh.status === 'succeeded') {
            newlyInstalled.push(fresh);
          }
          if (fresh.status === 'succeeded') {
            notice(`${fresh.action === 'install' ? 'Installed' : 'Updated'} ${fresh.harness} on host.`);
          } else {
            notice(`${fresh.harness} ${fresh.action} ${fresh.status}${fresh.error ? `: ${fresh.error}` : ''}.`);
          }
        }
      } catch { /* Keep polling next cycle on transient read error. */ }
    }
    renderHostHarnesses();
    if (anyCompleted) {
      await loadHostHarnesses(true);
      await refreshFleet().catch(() => {});
      for (const installedJob of newlyInstalled) {
        const entry = (hostHarnessesState.data?.harnesses || []).find(h => h.kind === installedJob.harness);
        showHarnessSyncBanner(installedJob.harness, entry?.label || installedJob.harness, hostHarnessesState.data?.hostname);
      }
    }
  } finally {
    hostHarnessesState.polling = false;
    scheduleHostHarnessPoll();
  }
}

async function loadHostHarnesses(refresh = false) {
  const statusEl = $('#host-harnesses-status');
  if (statusEl && refresh) statusEl.textContent = 'Refreshing host harnesses...';
  const data = await api(`/api/host/harnesses?refresh=${refresh ? 'true' : 'false'}`);
  hostHarnessesState.data = data;
  for (const job of data.jobs || []) {
    const existing = hostHarnessesState.jobs.get(job.job_id);
    hostHarnessesState.jobs.set(job.job_id, {...(existing || {}), ...job});
    if (!hostHarnessesState.prevStatus.has(job.job_id)) {
      hostHarnessesState.prevStatus.set(job.job_id, job.status);
    }
  }
  for (const item of data.harnesses || []) {
    for (const ref of [item.active_job, item.last_job]) {
      if (ref && ref.job_id) {
        hostHarnessesState.jobs.set(ref.job_id, ref);
        if (!hostHarnessesState.prevStatus.has(ref.job_id)) {
          hostHarnessesState.prevStatus.set(ref.job_id, ref.status);
        }
      }
    }
  }
  renderHostHarnesses();
  if (statusEl) {
    statusEl.textContent = `Detected ${data.detected_count ?? 0} of ${(data.harnesses || []).length} harnesses on ${data.hostname || 'host'}.`;
  }
  scheduleHostHarnessPoll();
}

async function runHostHarnessOperation(item, op) {
  const confirmed = await confirmHarnessOperation(item, op);
  if (!confirmed) return;
  const statusEl = $('#host-harnesses-status');
  if (statusEl) statusEl.textContent = `Starting ${op} for ${item.label || item.kind} on host...`;
  const job = await api(`/api/host/harnesses/${encodeURIComponent(item.kind)}/${encodeURIComponent(op)}`, 'POST', {});
  hostHarnessesState.jobs.set(job.job_id, job);
  hostHarnessesState.prevStatus.set(job.job_id, job.status);
  if (statusEl) statusEl.textContent = `${op === 'install' ? 'Installing' : 'Updating'} ${item.label || item.kind} in terminal ${job.terminal_address}...`;
  notice(`Started ${op} for ${item.kind} (terminal ${job.terminal_address}).`);
  const details = $('#host-harness-logs');
  if (details) {
    details.hidden = false;
    details.open = true;
  }
  await loadHostHarnesses(false);
  await refreshFleet().catch(() => {});
  scheduleHostHarnessPoll();
}

async function cancelHostHarnessJob(jobId) {
  const updated = await api(`/api/host/harnesses/jobs/${encodeURIComponent(jobId)}/cancel`, 'POST', {});
  hostHarnessesState.jobs.set(updated.job_id, updated);
  hostHarnessesState.prevStatus.set(updated.job_id, updated.status);
  notice(`Cancelled ${updated.action} for ${updated.harness}.`);
  await loadHostHarnesses(true);
  await refreshFleet().catch(() => {});
}

const SYSTEM_TABS = ['harnesses', 'catalog', 'devices'];
const LEGACY_SYSTEM_ROUTES = new Set(['system', 'harnesses', 'catalog', 'devices']);
const SETTINGS_SUBROUTES = new Set(['aihead', 'workflows', 'ergo', 'orchestration', 'council', 'delegation', 'models', 'available', 'voice', 'stt']);
const systemState = {
  activeTab: 'harnesses',
  sttTesting: false,
  sttBusy: false,
};

function setSystemTab(tabId) {
  const next = SYSTEM_TABS.includes(tabId) ? tabId : 'harnesses';
  systemState.activeTab = next;
  const tablist = $('#system-tabs');
  if (tablist) {
    for (const btn of tablist.querySelectorAll('[data-system-view-tab]')) {
      const active = btn.dataset.systemViewTab === next;
      btn.setAttribute('aria-selected', String(active));
      btn.tabIndex = active ? 0 : -1;
    }
  }
  for (const id of SYSTEM_TABS) {
    const panel = $(`#system-panel-${id}`);
    if (panel) panel.hidden = id !== next;
  }
}

function initSystemTabs() {
  const tablist = $('#system-tabs');
  if (!tablist) return;
  for (const btn of tablist.querySelectorAll('[data-system-view-tab]')) {
    btn.addEventListener('click', () => {
      const tabId = btn.dataset.systemViewTab;
      setSystemTab(tabId);
      ensureSystemTabLoaded(tabId).catch(e => notice(e.message));
    });
  }
  tablist.addEventListener('keydown', e => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
    e.preventDefault();
    const idx = SYSTEM_TABS.indexOf(systemState.activeTab);
    let nextIdx = idx;
    if (e.key === 'ArrowRight') nextIdx = (idx + 1) % SYSTEM_TABS.length;
    else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + SYSTEM_TABS.length) % SYSTEM_TABS.length;
    else if (e.key === 'Home') nextIdx = 0;
    else if (e.key === 'End') nextIdx = SYSTEM_TABS.length - 1;
    const nextId = SYSTEM_TABS[nextIdx];
    setSystemTab(nextId);
    $(`#system-tab-${nextId}`)?.focus();
    ensureSystemTabLoaded(nextId).catch(err => notice(err.message));
  });
}

function formatSystemRefreshedTime(epochSec) {
  if (!epochSec) return '';
  const date = new Date(Number(epochSec) * 1000);
  if (Number.isNaN(date.valueOf())) return '';
  return date.toLocaleTimeString();
}

function renderSystemRefreshButtons() {
  const refreshAllBtn = $('#system-refresh-all-models');
  const refreshHarnessBtn = $('#system-refresh-harness-models');
  const harnessSelect = $('#system-catalog-harness');
  const statusEl = $('#system-models-refresh-status');
  const st = settingsController.getState();
  const harness = harnessSelect?.value || '';
  const refreshingAll = settingsController.isRefreshingAllModels();
  const harnessBusy = harness ? settingsController.isRefreshingModels(harness) : false;
  const anyBusy = settingsController.isRefreshingModels();

  if (refreshAllBtn) {
    refreshAllBtn.disabled = anyBusy;
    refreshAllBtn.textContent = refreshingAll ? 'Refreshing...' : 'Refresh All Models';
    refreshAllBtn.setAttribute('aria-busy', String(refreshingAll));
  }
  if (refreshHarnessBtn) {
    refreshHarnessBtn.disabled = !harness || harnessBusy || refreshingAll;
    refreshHarnessBtn.textContent = harnessBusy ? 'Refreshing...' : `Refresh ${harness || 'Harness'} Models`;
    refreshHarnessBtn.setAttribute('aria-busy', String(harnessBusy));
  }
  if (statusEl) {
    const lastTs = (harness && st.modelRefreshedByHarness?.[harness]) || st.modelRefreshAt;
    const tsText = formatSystemRefreshedTime(lastTs);
    const parts = [];
    if (st.modelRefreshStatus) parts.push(st.modelRefreshStatus);
    if (tsText) parts.push(`Last refreshed: ${tsText}`);
    statusEl.textContent = parts.join(' · ');
  }
}

function populateSystemHarnessSelect(selectEl, harnesses) {
  if (!selectEl) return;
  const prev = selectEl.value;
  selectEl.replaceChildren();
  for (const h of harnesses) {
    selectEl.add(new Option(`${h.value} — ${h.label}`, h.value));
  }
  if (prev && harnesses.some(h => h.value === prev)) selectEl.value = prev;
  else if (harnesses.length) selectEl.value = harnesses[0].value;
}

function renderSystemCatalog() {
  const harnesses = settingsController.getHarnesses();
  populateSystemHarnessSelect($('#system-catalog-harness'), harnesses);
  renderSystemRefreshButtons();
}

function renderSystemVoice() {
  const stt = settingsController.getSttStatus();
  const statusEl = $('#system-stt-key-status');
  const clearBtn = $('#system-stt-key-clear');
  if (statusEl) {
    const keySource = stt.api_key_source || 'none';
    const labelText = keySource === 'env'
      ? 'Set via environment (AIHEAD_STT_API_KEY / STT_API_KEY)'
      : keySource === 'stored'
        ? 'Stored in stt_secrets.json (write-only, mode 0600)'
        : 'Not set';
    statusEl.textContent = `Status: ${labelText}`;
    statusEl.className = `chip ${stt.api_key_set ? 'good' : 'muted'}`;
  }
  if (clearBtn) clearBtn.disabled = systemState.sttBusy || stt.api_key_source !== 'stored';
}

async function ensureSystemTabLoaded(tabId) {
  if (tabId === 'harnesses') {
    await Promise.all([settingsController.ensureLoaded().catch(() => {}), loadHostHarnesses(false)]);
    return;
  }
  if (tabId === 'catalog') {
    await settingsController.ensureLoaded();
    renderSystemCatalog();
    await loadAihead();
    return;
  }
  if (tabId === 'devices') {
    await loadDevices();
  }
}

$('#system-catalog-harness')?.addEventListener('change', renderSystemRefreshButtons);
$('#system-refresh-all-models')?.addEventListener('click', action(async () => {
  await settingsController.refreshModels({all: true});
  renderSystemCatalog();
}));
$('#system-refresh-harness-models')?.addEventListener('click', action(async () => {
  const harness = $('#system-catalog-harness')?.value || '';
  if (!harness) return;
  await settingsController.refreshModels({harness});
  renderSystemCatalog();
}));
$('#system-evaluate-models')?.addEventListener('click', action(async () => {
  const btn = $('#system-evaluate-models');
  const statusEl = $('#system-evaluate-status');
  if (btn) btn.disabled = true;
  if (statusEl) statusEl.textContent = 'Evaluating unrated models...';
  try {
    const res = await settingsController.evaluateUnrated();
    if (statusEl && res) {
      statusEl.textContent = res.evaluated_count > 0
        ? `Evaluated ${res.evaluated_count} model(s) (${res.skipped_count} skipped, ${res.unresolved_count} unresolved). Staged in Settings > Models; save there to persist.`
        : `No new ratings resolved (${res.skipped_count} already rated, ${res.unresolved_count} unresolved).`;
    }
    renderSystemCatalog();
  } catch (err) {
    if (statusEl) statusEl.textContent = err.message || 'Evaluation failed.';
  } finally {
    if (btn) btn.disabled = false;
  }
}));
$('#system-stt-key-set')?.addEventListener('click', async () => {
  const input = $('#system-stt-api-key');
  const msg = $('#system-stt-key-message');
  const btn = $('#system-stt-key-set');
  const apiKey = input?.value?.trim() || '';
  if (!apiKey) {
    if (msg) msg.textContent = 'Enter an API key first.';
    return;
  }
  systemState.sttBusy = true;
  if (btn) btn.disabled = true;
  renderSystemVoice();
  try {
    await settingsController.saveSttSecret({apiKey});
    if (input) input.value = '';
    if (msg) msg.textContent = 'Saved API key to stt_secrets.json.';
    notice('STT API key saved.');
  } catch (err) {
    if (msg) msg.textContent = err.message || 'Failed to save API key.';
    notice(err.message);
  } finally {
    systemState.sttBusy = false;
    if (btn) btn.disabled = false;
    renderSystemVoice();
  }
});
$('#system-stt-key-clear')?.addEventListener('click', async () => {
  const msg = $('#system-stt-key-message');
  systemState.sttBusy = true;
  renderSystemVoice();
  try {
    await settingsController.saveSttSecret({clear: true});
    if ($('#system-stt-api-key')) $('#system-stt-api-key').value = '';
    if (msg) msg.textContent = 'Cleared stored API key from stt_secrets.json.';
    notice('Stored STT API key cleared.');
  } catch (err) {
    if (msg) msg.textContent = err.message || 'Failed to clear API key.';
    notice(err.message);
  } finally {
    systemState.sttBusy = false;
    renderSystemVoice();
  }
});
$('#system-stt-test-btn')?.addEventListener('click', async () => {
  if (systemState.sttTesting) return;
  const btn = $('#system-stt-test-btn');
  const resultEl = $('#system-stt-test-result');
  const apiKey = $('#system-stt-api-key')?.value?.trim() || '';
  systemState.sttTesting = true;
  if (btn) { btn.disabled = true; btn.textContent = 'Testing...'; }
  if (resultEl) { resultEl.hidden = true; resultEl.className = 'stt-test-result'; resultEl.textContent = ''; }
  try {
    const r = await settingsController.testSttConnection({apiKey});
    if (resultEl) {
      const meta = [r.provider, r.latency_ms != null ? `${r.latency_ms} ms` : ''].filter(Boolean).join(' · ');
      resultEl.textContent = `${r.ok ? 'OK' : 'Failed'}${meta ? ` (${meta})` : ''}: ${r.message || ''}`;
      resultEl.className = r.ok ? 'stt-test-result ok' : 'stt-test-result err';
      resultEl.hidden = false;
    }
  } catch (err) {
    if (resultEl) {
      resultEl.textContent = `Failed: ${err.message || 'Connection test failed.'}`;
      resultEl.className = 'stt-test-result err';
      resultEl.hidden = false;
    }
  } finally {
    systemState.sttTesting = false;
    if (btn) { btn.disabled = false; btn.textContent = 'Test Connection'; }
  }
});

$('#host-harnesses-refresh')?.addEventListener('click', action(() => loadHostHarnesses(true)));
$('#host-harness-sync-dismiss')?.addEventListener('click', hideHarnessSyncBanner);
$('#host-harness-sync-btn')?.addEventListener('click', action(async () => {
  const target = hostHarnessesState.syncTarget;
  if (!target) return;
  const btn = $('#host-harness-sync-btn');
  const statusEl = $('#host-harnesses-status');
  btn.disabled = true;
  if (statusEl) statusEl.textContent = `Syncing canonical skills for ${target.kind} onto host...`;
  try {
    const res = await api('/api/host/skills/install', 'POST', {harnesses: [target.kind]});
    notice(`Synced ${res.count} skill file(s) for ${target.kind} on ${res.hostname || 'host'}.`);
    if (statusEl) statusEl.textContent = `Synced ${res.count} skill file(s) for ${target.kind}.`;
    hideHarnessSyncBanner();
    await loadHostHarnesses(true);
    refreshTerminalSkillWarning();
  } finally {
    btn.disabled = false;
  }
}));
async function loadSkillDetail() {try {const harness=$('#skill-harness').value;state.skillDetail=await api(`/api/skills/${encodeURIComponent(state.skill)}${harness?`?harness=${encodeURIComponent(harness)}`:''}`);renderSkill();}catch(e){notice(e.message);}}
function renderSkill() {$('#skill-description').textContent=state.skills.find(s=>s.name===state.skill)?.description||'';$('#skill-launch').textContent=`Launch with /${state.skill}`;$('#skill-content').textContent=state.skillDetail?.[state.part]||'No content available.';}
$('#skill-harness').onchange=loadSkillDetail;$('#skill-parts').onclick=e=>{const b=e.target.closest('[data-part]');if(b){state.part=b.dataset.part;renderSkill();}};
async function readArtifact(relative) { const result=await api(`/api/runs/artifact?path=${encodeURIComponent(relative)}`);$('#artifact-title').textContent=result.path;$('#artifact-content').textContent=result.content;switchView('skills');$('#reports').open=true; }
async function loadRuns() {try {const data=await api('/api/runs');const list=$('#runs-list'), inspector=$('#inspector-artifacts');list.replaceChildren();inspector.replaceChildren();for(const run of data.runs||[]) {const details=document.createElement('details');const summary=text('summary',run.run_id);details.append(summary);for(const file of run.files||[]) {const name=typeof file==='string'?file:(file.path||file.name);if(!name)continue;const relative=name.startsWith(`${run.run_id}/`)?name:`${run.run_id}/${name}`;const b=text('button',name);b.onclick=action(()=>readArtifact(relative));details.append(b);if(/(?:^|\/)(?:plan|scout_report|final_plan|review_report)\.md$/.test(name)){const link=text('button',`${run.run_id} / ${name}`);link.onclick=action(()=>readArtifact(relative));inspector.append(link);}}list.append(details);}if(!(data.runs||[]).length)list.append(text('p','No runs found.'));}catch(e){notice(e.message);}}
$('#runs-refresh').onclick=loadRuns;
const sttController = createSTTController({
  micButton: $('#send-mic'),
  cancelButton: $('#send-mic-cancel'),
  statusEl: $('#stt-status'),
  input: $('#send-text'),
  sendAction: async transcript => terminalAction('send', {text: transcript, force: $('#send-force').checked}),
  notice,
  fetchStatus: () => api('/api/stt/status'),
  getSelectedTerminal: () => state.selected,
  getConnectionId: () => state.conn,
});
const agentChatSTTController = createSTTController({
  micButton: $('#agent-chat-mic'),
  cancelButton: $('#agent-chat-mic-cancel'),
  statusEl: $('#agent-chat-stt-status'),
  input: $('#agent-chat-text'),
  sendAction: async (transcript, sessionId) => {
    const target = agentChatTarget();
    if (!target || target.id !== sessionId) throw new Error('AgentChat session changed. Choose the recipient again.');
    await sendAgentChatMessage(transcript, target);
  },
  notice,
  getSelectedTerminal: () => $('#view-agent-chat').hidden ? null : agentChatTarget()?.id,
  getConnectionId: () => state.conn,
});
async function refreshSTTStatus() {
  agentChatSTTController.updateStatus(await sttController.refreshStatus());
}
const settingsController = createSettingsController({
  api,
  notice,
  onSaved: async () => {
    await Promise.all([loadAihead(), loadSkills(), refreshSTTStatus()]);
    renderHostHarnesses();
    renderSystemVoice();
  },
  onHarnessesChanged: () => renderHostHarnesses(),
  onModelsRefreshed: async () => {
    await loadAihead();
    renderHostHarnesses();
    renderSystemCatalog();
  },
  onOpenSystem: subtab => switchView('system', {subtab}),
  onOpenExperts: () => switchView('experts'),
});

function resolveInitialRoute(pathname = location.pathname, hash = location.hash) {
  const cleanHash = String(hash || '').replace(/^#\/?/, '').trim();
  const [hashPath, hashQuery] = cleanHash.split('?');
  const parts = hashPath.split('/').filter(Boolean);
  const queryTab = hashQuery ? new URLSearchParams(hashQuery).get('tab') : null;
  const candidate = (parts[0] === 'settings' && (parts[1] || queryTab))
    ? (parts[1] || queryTab)
    : (parts[0] === 'system' ? (parts[1] || 'harnesses') : parts[0]);
  if (parts[0] === 'experts' || candidate === 'experts' || pathname === '/experts') {
    return {view: 'experts'};
  }
  if ((parts[0] === 'system' && (parts[1] === 'voice' || parts[1] === 'voice-tools')) || candidate === 'voice-tools') {
    return {view: 'settings', settingsTab: 'voice'};
  }
  if (parts[0] === 'system' || LEGACY_SYSTEM_ROUTES.has(candidate)) {
    const mapped = SYSTEM_TABS.includes(candidate) ? candidate : 'harnesses';
    return {view: 'system', subtab: mapped};
  }
  if (parts[0] === 'settings' || pathname === '/aihead') {
    const settingsTab = SETTINGS_SUBROUTES.has(parts[1] || queryTab) ? (parts[1] || queryTab) : null;
    return {view: 'settings', settingsTab};
  }
  if (pathname === '/system') return {view: 'system', subtab: 'harnesses'};
  if (parts[0] === 'crons') return {view: 'crons'};
  if (parts[0] === 'tasks') return {view: 'tasks'};
  return {view: 'terminals'};
}

function setupViews() {
  const reports=document.createElement('details');reports.id='reports';reports.className='card wide';reports.append(text('summary','Saved Reports (.orchestration/)'));const old=$('#legacy-runs');reports.append($('#runs-refresh'),old.querySelector('.archive'));$('#view-skills .grid').append(reports);
  initSystemTabs();
  settingsController.init();
}
const eventStream = (() => {
  let source = null, socket = null, delay = 1000, retry = null, timeout = null, token = 0;
  function clearHandles() {
    clearTimeout(retry); retry = null;
    clearTimeout(timeout); timeout = null;
    if (source) { try { source.close(); } catch {} source = null; }
    if (socket) {
      const old = socket;
      socket = null;
      try { old.onopen = old.onmessage = old.onerror = old.onclose = null; old.close(); } catch {}
    }
  }
  function record(currentToken, type, data) {
    if (currentToken !== token) return;
    if (!state.eventsPaused) {
      const li = text('li', `${type} ${typeof data === 'string' ? data : JSON.stringify(data)}`);
      $('#event-list').prepend(li);
      while ($('#event-list').children.length > 100) $('#event-list').lastElementChild.remove();
    }
    refreshFleet().then(health).catch(() => {});
    refreshCenters();
  }
  function fallback(currentToken) {
    if (currentToken !== token || source) return;
    const connection = $('#connection');
    const sseUrl = withQueryParams('/api/events', {conn: state.conn});
    const es = new EventSource(sseUrl);
    source = es;
    es.onopen = () => {
      if (currentToken !== token || source !== es) return;
      connection.textContent = 'LIVE';
      setConnectionStatus('connected');
    };
    es.onerror = () => {
      if (currentToken !== token || source !== es) return;
      connection.textContent = 'RECONNECTING';
      setConnectionStatus('connecting');
    };
    for (const type of ['snapshot', 'core', 'resync']) {
      es.addEventListener(type, event => record(currentToken, type, event.data));
    }
  }
  function connect(currentToken) {
    if (currentToken !== token) return;
    const connection = $('#connection');
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsPath = withQueryParams('/ws/events', {conn: state.conn});
    let ws;
    try { ws = new WebSocket(`${scheme}//${location.host}${wsPath}`); }
    catch {
      fallback(currentToken);
      retry = setTimeout(() => connect(currentToken), delay);
      delay = Math.min(delay * 2, 30000);
      return;
    }
    socket = ws;
    let opened = false;
    timeout = setTimeout(() => { if (!opened && socket === ws) ws.close(); }, 5000);
    ws.onopen = () => {
      if (currentToken !== token || socket !== ws) return;
      opened = true;
      clearTimeout(timeout); timeout = null;
      delay = 1000;
      if (source) { try { source.close(); } catch {} source = null; }
      connection.textContent = 'LIVE';
      setConnectionStatus('connected');
    };
    ws.onmessage = event => {
      if (currentToken !== token || socket !== ws) return;
      try {
        const data = JSON.parse(event.data);
        if (['snapshot', 'event', 'resync'].includes(data.type)) record(currentToken, data.type, data);
      } catch { /* Ignore malformed frames. */ }
    };
    ws.onerror = () => { if (socket === ws) ws.close(); };
    ws.onclose = () => {
      if (currentToken !== token || socket !== ws) return;
      socket = null;
      clearTimeout(timeout); timeout = null;
      connection.textContent = 'RECONNECTING';
      setConnectionStatus('connecting');
      fallback(currentToken);
      clearTimeout(retry);
      retry = setTimeout(() => connect(currentToken), delay);
      delay = Math.min(delay * 2, 30000);
    };
  }
  return {
    stop() { token += 1; clearHandles(); },
    restart() {
      token += 1;
      const currentToken = token;
      delay = 1000;
      clearHandles();
      const connection = $('#connection');
      if (connection) connection.textContent = 'CONNECTING';
      setConnectionStatus('connecting');
      connect(currentToken);
    },
  };
})();
function stream() { eventStream.restart(); }
$('#events-pause').onclick=e=>{state.eventsPaused=!state.eventsPaused;e.currentTarget.textContent=state.eventsPaused?tr('btn.resume','Resume'):tr('btn.pause','Pause');};$('#events-clear').onclick=()=>$('#event-list').replaceChildren();
const centers={items:[], plans:[], filter:'pending', planFilter:'all', selected:null, detail:null, view:'plan', inboxKey:'', plansKey:''};
const inboxOpenState=new Map();
const viewNames={plan:'1. Plan',summary:'2. Persona / AiHead Summary & Decisions',spec:'3. Spec',prompt:'4. Original Prompt'};
const nice=value=>String(value||'unknown').split('_').map(word=>word.charAt(0).toUpperCase()+word.slice(1)).join(' ');
const isRawDropStem=value=>/^\d{10,}-[a-f0-9]{6,}$/i.test(String(value||'').trim());
const sourceName=item=>{const role=({aihead:'AiHead','herdr-master':'Herdr-Master'})[item.source_role]||nice(item.source_role);const name=String(item.source_name||'').trim();return name&&!isRawDropStem(name)?`${role} · ${name}`:role;};
function countBadge(selector,count) { const badge=$(selector); badge.hidden=!(count>0); badge.textContent=String(count||0); }
function pill(value) { const labels={approved_by_ai:'Approved by AI'};const el=text('span',trStatus(value,labels[value]||nice(value)),'center-pill');if(['pending','approved_by_ai','approved','changes_requested','archived','answered','dismissed'].includes(value))el.classList.add(`status-${value}`);if(['question','blocker','update'].includes(value))el.classList.add(`kind-${value}`);return el; }
function centerButton(label,handler,cls='') {const button=text('button',label,cls);button.type='button';button.onclick=action(handler);return button;}
function sessionButton(item) { return centerButton(tr('btn.openSession','Open Session'),()=>openTerminal(item.source_terminal)); }
function confirmDeletion(message) {const dialog=$('#confirm-dialog');$('#confirm-message').textContent=message;dialog.returnValue='cancel';return new Promise(resolve=>{dialog.addEventListener('close',()=>resolve(dialog.returnValue==='delete'),{once:true});dialog.showModal();});}
async function clearCenter(kind) {if(!await confirmDeletion(`Delete all non-pending ${kind}? Pending items are kept.`))return;await api(`/api/${kind}/clear-non-pending`,'POST',{});if(kind==='inbox')await refreshInbox();else {centers.selected=null;centers.detail=null;$('#plan-detail').replaceChildren(text('p','Select a plan to review.'));await refreshPlans();}}
$('#inbox-clear').onclick=action(()=>clearCenter('inbox'));
$('#plans-clear').onclick=action(()=>clearCenter('plans'));
const INBOX_NOTIFY_PREF_KEY = 'aihead.inbox.notifications';
const INBOX_SEEN_IDS_KEY = 'aihead.inbox.seenIds';
const INBOX_NOTIFY_KINDS = new Set(['question', 'blocker']);
const INBOX_SEEN_MAX = 500;
let inboxInitialLoadDone = false;
function loadSeenInboxIds() {
  try {
    const raw = JSON.parse(localStorage.getItem(INBOX_SEEN_IDS_KEY) || '[]');
    return new Set(Array.isArray(raw) ? raw.filter(id => typeof id === 'string') : []);
  } catch {
    return new Set();
  }
}
const seenInboxIds = loadSeenInboxIds();
function saveSeenInboxIds() {
  try {
    const arr = [...seenInboxIds];
    localStorage.setItem(INBOX_SEEN_IDS_KEY, JSON.stringify(arr.slice(-INBOX_SEEN_MAX)));
  } catch {}
}
function inboxNotificationsSupported() {
  return typeof Notification !== 'undefined' && typeof Notification.requestPermission === 'function';
}
function inboxNotificationsEnabled() {
  try { return localStorage.getItem(INBOX_NOTIFY_PREF_KEY) === '1'; } catch { return false; }
}
function setInboxNotificationsEnabled(on) {
  try { localStorage.setItem(INBOX_NOTIFY_PREF_KEY, on ? '1' : '0'); } catch {}
}
function updateInboxNotifyButton() {
  const btn = $('#inbox-notify-toggle');
  if (!btn) return;
  if (!inboxNotificationsSupported()) {
    btn.disabled = true;
    btn.setAttribute('aria-pressed', 'false');
    btn.textContent = tr('inbox.notificationsUnavailable', 'Notifications unavailable');
    btn.title = 'Browser notifications require HTTPS and a supported browser.';
    return;
  }
  const perm = Notification.permission;
  const enabled = inboxNotificationsEnabled() && perm === 'granted';
  btn.disabled = perm === 'denied';
  btn.setAttribute('aria-pressed', String(enabled));
  if (perm === 'denied') {
    btn.textContent = tr('inbox.notificationsBlocked', 'Notifications blocked');
    btn.title = 'Allow notifications in browser site settings to enable Inbox alerts.';
  } else {
    btn.textContent = enabled ? tr('inbox.notificationsOn', 'Notifications: On') : tr('inbox.notificationsOff', 'Notifications: Off');
    btn.title = enabled ? 'Disable browser notifications for new Inbox questions and blockers.' : 'Enable browser notifications for new Inbox questions and blockers.';
  }
}
function showInboxNotification(item) {
  if (!inboxNotificationsSupported() || Notification.permission !== 'granted') return;
  const kindLabel = nice(item.kind || 'question');
  const title = `${kindLabel}: ${item.title || tr('inbox.untitled', 'Untitled')}`;
  const rawBody = String(item.body || '').replace(/\s+/g, ' ').trim();
  const body = rawBody.length > 160 ? `${rawBody.slice(0, 157)}...` : rawBody;
  const options = { body, tag: `inbox-${item.id}`, icon: '/static/icon-192.png', data: { view: 'inbox', id: item.id } };
  const fallbackNotify = () => {
    try {
      const n = new Notification(title, options);
      n.onclick = () => {
        if (typeof window.focus === 'function') window.focus();
        switchView('inbox');
        if (typeof n.close === 'function') n.close();
      };
    } catch {}
  };
  if (typeof navigator !== 'undefined' && navigator.serviceWorker && window.isSecureContext) {
    if (typeof navigator.serviceWorker.getRegistration === 'function') {
      navigator.serviceWorker.getRegistration()
        .then(existing => {
          if (!existing) {
            fallbackNotify();
            return null;
          }
          return navigator.serviceWorker.ready
            .then(reg => (typeof reg?.showNotification === 'function' ? reg.showNotification(title, options) : fallbackNotify()));
        })
        .catch(() => fallbackNotify());
      return;
    }
    navigator.serviceWorker.ready
      .then(reg => (typeof reg?.showNotification === 'function' ? reg.showNotification(title, options) : fallbackNotify()))
      .catch(() => fallbackNotify());
    return;
  }
  fallbackNotify();
}
function notifyNewInboxItems(items) {
  const list = Array.isArray(items) ? items : [];
  let changed = false;
  if (!inboxInitialLoadDone) {
    inboxInitialLoadDone = true;
    for (const item of list) {
      if (item && item.id && !seenInboxIds.has(item.id)) {
        seenInboxIds.add(item.id);
        changed = true;
      }
    }
    if (changed) saveSeenInboxIds();
    return;
  }
  const canNotify = inboxNotificationsEnabled() && inboxNotificationsSupported() && Notification.permission === 'granted';
  for (const item of list) {
    if (!item || !item.id || seenInboxIds.has(item.id)) continue;
    seenInboxIds.add(item.id);
    changed = true;
    if (canNotify && item.status === 'pending' && INBOX_NOTIFY_KINDS.has(item.kind)) {
      showInboxNotification(item);
    }
  }
  if (changed) saveSeenInboxIds();
}
async function toggleInboxNotifications() {
  if (!inboxNotificationsSupported()) {
    notice('Browser notifications are unavailable in this context (requires HTTPS and a supported browser).');
    updateInboxNotifyButton();
    return;
  }
  if (inboxNotificationsEnabled() && Notification.permission === 'granted') {
    setInboxNotificationsEnabled(false);
    updateInboxNotifyButton();
    return;
  }
  let perm = Notification.permission;
  if (perm === 'default') perm = await Notification.requestPermission();
  if (perm === 'granted') {
    setInboxNotificationsEnabled(true);
    for (const item of centers.items) { if (item?.id) seenInboxIds.add(item.id); }
    saveSeenInboxIds();
    notice('Inbox notifications enabled.');
  } else {
    setInboxNotificationsEnabled(false);
    if (perm === 'denied') notice('Notification permission denied in browser settings.');
  }
  updateInboxNotifyButton();
}
const inboxNotifyBtn = $('#inbox-notify-toggle');
if (inboxNotifyBtn) {
  inboxNotifyBtn.onclick = action(toggleInboxNotifications);
  updateInboxNotifyButton();
}
if (typeof navigator !== 'undefined' && navigator.serviceWorker && typeof navigator.serviceWorker.addEventListener === 'function') {
  navigator.serviceWorker.addEventListener('message', event => {
    if (event.data?.type === 'inbox-notification-click') switchView('inbox');
  });
}
async function refreshInbox() {
  if (refreshInbox.flight) { refreshInbox.again = true; return refreshInbox.flight; }
  refreshInbox.flight = (async () => {
    try {
      do {
        refreshInbox.again = false;
        const gen = typeof connectionGeneration === 'number' ? connectionGeneration : 0;
        try {
          const data=await api('/api/inbox');
          if (typeof connectionGeneration === 'number' && gen !== connectionGeneration) continue;
          centers.items=data.items||[];
          notifyNewInboxItems(centers.items);
          countBadge('#inbox-badge',data.unread_count ?? centers.items.filter(i=>i.status==='pending').length);
          const key=JSON.stringify(centers.items);
          if(key!==centers.inboxKey) {centers.inboxKey=key;renderInbox();}
        } catch (error) {
          if (!refreshInbox.again && (typeof connectionGeneration !== 'number' || gen === connectionGeneration)) throw error;
        }
      } while (refreshInbox.again);
    } finally {
      refreshInbox.flight = null;
    }
  })();
  return refreshInbox.flight;
}
function buildInboxReplyForm(item, {placeholder=tr('inbox.replyPlaceholder','Write a reply... (Enter or Ctrl+Enter to send)'), followUp=false}={}) {
  const form=document.createElement('form'); form.className='composer';
  const input=document.createElement('textarea'); input.rows=2; input.required=true; input.placeholder=placeholder; input.setAttribute('aria-label',`${followUp?'Follow-up reply':'Reply'} to ${item.title||'item'}`);
  const send=text('button',tr('btn.sendReply','Send Reply'),'primary'); send.type='submit';
  input.addEventListener('keydown',e=>{if(e.key==='Enter'&&(!e.shiftKey||e.ctrlKey||e.metaKey)){e.preventDefault();if(!e.repeat&&!send.disabled)form.requestSubmit();}});
  form.append(input,send);
  form.onsubmit=action(async e=>{
    e.preventDefault();
    const value=input.value.trim();
    if(!value) return;
    send.disabled=true;
    try {
      const result=await inboxReply(item,value,followUp);
      if(result.delivery?.skipped) {
        // Item is no longer pending: nothing was recorded, so keep the user's text.
        // Keep the stale card and the typed text; the periodic poll refreshes the list.
        notice('Item already answered - reply not delivered. Use Send follow-up to force delivery.');
        return;
      }
      input.value='';
      if(result.delivered===false) {
        const err=result.delivery?.error;
        notice(err?`Delivery failed: ${err}`:'Reply recorded, but not delivered to the source session.');
      } else notice(followUp?'Follow-up reply delivered.':'Reply delivered.');
      await refreshInbox();
    } finally {
      send.disabled=false;
    }
  });
  return form;
}
// Construct Markdown with DOM nodes only: raw HTML and unsafe URLs stay text.
function renderCenterMarkdown(value) {
  const root=document.createElement('div');root.className='center-markdown';
  function inline(parent, value) {
    const pattern=/(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*|\[[^\]]+\]\([^\s)]+\))/g;let last=0;
    for(const match of value.matchAll(pattern)) {
      parent.append(document.createTextNode(value.slice(last,match.index)));const token=match[0];let node;
      if(token[0]==='[') {const parts=token.match(/^\[([^\]]+)\]\(([^)]+)\)$/);try {const url=new URL(parts[2]);if(!['http:','https:'].includes(url.protocol))throw new Error('unsafe');node=document.createElement('a');node.href=url.href;node.target='_blank';node.rel='noopener noreferrer';node.textContent=parts[1];} catch {node=document.createTextNode(token);}}
      else {const strong=token.startsWith('**');node=document.createElement(token[0]==='`'?'code':strong?'strong':'em');node.textContent=token.slice(strong?2:1,strong?-2:-1);}
      parent.append(node);last=match.index+token.length;
    } parent.append(document.createTextNode(value.slice(last)));
  }
  const lines=String(value||'').replace(/\r\n/g,'\n').split('\n');let i=0;
  while(i<lines.length) {
    const line=lines[i];if(!line.trim()){i++;continue;}
    if(/^\s*```/.test(line)){i++;const code=[];while(i<lines.length&&!/^\s*```/.test(lines[i]))code.push(lines[i++]);if(i<lines.length)i++;const pre=document.createElement('pre'),el=document.createElement('code');el.textContent=code.join('\n');pre.append(el);root.append(pre);continue;}
    const heading=line.match(/^(#{1,6})\s+(.+)$/);if(heading){const el=document.createElement(`h${heading[1].length}`);inline(el,heading[2]);root.append(el);i++;continue;}
    const list=line.match(/^\s*(?:([-*+])|(\d+)\.)\s+(.+)$/);if(list){const el=document.createElement(list[2]?'ol':'ul');while(i<lines.length){const m=lines[i].match(/^\s*(?:([-*+])|(\d+)\.)\s+(.+)$/);if(!m||Boolean(m[2])!==Boolean(list[2]))break;const li=document.createElement('li');inline(li,m[3]);el.append(li);i++;}root.append(el);continue;}
    const para=[];while(i<lines.length&&lines[i].trim()&&!/^\s*```|^#{1,6}\s+\S|^\s*(?:[-*+]|\d+\.)\s+\S/.test(lines[i]))para.push(lines[i++]);if(!para.length)para.push(lines[i++]);const p=document.createElement('p');para.forEach((line,index)=>{if(index)p.append(document.createElement('br'));inline(p,line);});root.append(p);
  } return root;
}
function renderInbox() {
  const list=$('#inbox-list'); list.replaceChildren();
  const items=centers.items.filter(item=>centers.filter==='all'||(centers.filter==='pending'?item.status==='pending':centers.filter==='questions'?['question','blocker'].includes(item.kind):item.kind==='update'));
  if(!items.length) {list.append(text('p',tr('inbox.empty','No items in this view.'),'empty'));return;}
  for(const item of items) {
    const card=document.createElement('details');card.className='card inbox-card';card.setAttribute('data-kind',item.kind||'update');card.setAttribute('data-status',item.status||'pending');const previous=inboxOpenState.get(item.id);card.open=previous?.status===item.status?previous.open:item.status==='pending';card.addEventListener('toggle',()=>inboxOpenState.set(item.id,{status:item.status,open:card.open}));const summary=document.createElement('summary');summary.className='center-summary'; const meta=document.createElement('div');meta.className='center-meta';meta.append(pill(item.kind),pill(item.status),text('span',sourceName(item),'center-source'));
    if(item.source_terminal) meta.append(text('span',item.source_terminal,'meta-chip meta-chip-terminal'));
    if(item.created_ms) {const date=new Date(item.created_ms);if(!Number.isNaN(date.valueOf())) {const time=text('time',date.toLocaleString());time.dateTime=date.toISOString();meta.append(time);}}
    summary.append(text('strong',item.title||tr('inbox.untitled','Untitled')),meta);if(item.status==='pending'&&item.options?.length)summary.append(text('small',tr('inbox.choicesAvailable','Choices available'),'center-hint'));card.append(summary,renderCenterMarkdown(item.body));
    if(item.reply) card.append(text('div',`${tr('inbox.replyPrefix','Reply')}: ${item.reply}`,'center-reply'));
    if(item.delivery_status==='failed'||item.delivery_error) {
      const errBox=document.createElement('div'); errBox.className='center-delivery-error';
      errBox.append(text('span',`${tr('inbox.deliveryFailed','Delivery failed')}: ${item.delivery_error||'Not delivered to source session.'}`));
      if(item.status==='pending'&&item.reply) {
        errBox.append(centerButton(tr('btn.retry','Retry'),async event=>{
          const button=event?.currentTarget; if(button) button.disabled=true;
          try {
            const result=await inboxReply(item,item.reply);
            if(result.delivered===false) {
              const err=result.delivery?.error;
              notice(err?`Delivery failed: ${err}`:'Delivery retry failed.');
            } else notice('Reply delivered.');
            await refreshInbox();
          } finally {
            if(button) button.disabled=false;
          }
        },'primary'));
      }
      card.append(errBox);
    }
    const controls=document.createElement('div'); controls.className='button-row inbox-card-actions';
    if(item.status==='pending') {
      if(Array.isArray(item.options)&&item.options.length) {const choices=document.createElement('div');choices.className='button-row center-choices';for(const choice of item.options) {const label=typeof choice==='string'?choice:choice?.label,value=typeof choice==='string'?choice:choice?.value;if(typeof label!=='string'||typeof value!=='string')continue;const recommended=item.recommended&&(item.recommended===value||item.recommended===label);choices.append(centerButton(`${label}${recommended?' · Recommended':''}`,async event=>{const button=event?.currentTarget; if(button) button.disabled=true; try {const result=await inboxReply(item,value);if(result.delivery?.skipped){notice('Item already answered - reply not delivered. Use Send follow-up to force delivery.');return;}if(result.delivered===false){const err=result.delivery?.error;notice(err?`Delivery failed: ${err}`:'Reply recorded, but not delivered to the source session.');}else notice('Reply delivered.');await refreshInbox();} finally {if(button) button.disabled=false; }},recommended?'primary':''));}card.append(choices);}
      card.append(buildInboxReplyForm(item));
      controls.append(centerButton(tr('btn.ackDismiss','Acknowledge / Dismiss'),async()=>{await api(`/api/inbox/${encodeURIComponent(item.id)}/dismiss`,'POST',{});await refreshInbox();}));
    } else if(item.source_terminal) {
      const details=document.createElement('details'); details.className='inbox-followup';
      details.append(text('summary',tr('btn.sendFollowUp','Send follow-up')),buildInboxReplyForm(item,{placeholder:tr('inbox.followUpPlaceholder','Write a follow-up reply... (Enter or Ctrl+Enter to send)'),followUp:true}));
      card.append(details);
    }
    controls.append(centerButton(tr('btn.delete','Delete'),async()=>{await api(`/api/inbox/${encodeURIComponent(item.id)}`,'DELETE');await refreshInbox();},'danger'));
    if(item.source_terminal) controls.append(sessionButton(item)); card.append(controls);list.append(card);
  }
}
$('#inbox-filters').onclick=e=>{const button=e.target.closest('[data-filter]');if(!button)return;centers.filter=button.dataset.filter;$$('#inbox-filters [data-filter]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));renderInbox();};
$('#inbox-refresh').onclick=action(refreshInbox);
async function refreshPlans() {
  if (refreshPlans.flight) { refreshPlans.again = true; return refreshPlans.flight; }
  refreshPlans.flight = (async () => {
    try {
      do {
        refreshPlans.again = false;
        const gen = typeof connectionGeneration === 'number' ? connectionGeneration : 0;
        try {
          const data=await api('/api/plans');
          if (typeof connectionGeneration === 'number' && gen !== connectionGeneration) continue;
          centers.plans=data.plans||[];
          countBadge('#plans-badge',data.pending_count ?? centers.plans.filter(p=>p.status==='pending').length);
          const key=JSON.stringify(centers.plans);
          if(key!==centers.plansKey) {centers.plansKey=key;renderPlanList();}
        } catch (error) {
          if (!refreshPlans.again && (typeof connectionGeneration !== 'number' || gen === connectionGeneration)) throw error;
        }
      } while (refreshPlans.again);
    } finally {
      refreshPlans.flight = null;
    }
  })();
  return refreshPlans.flight;
}
function appendPlanMetaChips(container, plan, {includeTime = true} = {}) {
  let count = 0;
  const addChip = (label, value, cls = '') => {
    const cleaned = String(value || '').trim();
    if (!cleaned) return;
    const chip = document.createElement('span');
    chip.className = `meta-chip${cls ? ` ${cls}` : ''}`;
    if (label) {
      chip.append(text('span', label, 'meta-chip-label'), document.createTextNode(cleaned));
    } else {
      chip.textContent = cleaned;
    }
    container.append(chip);
    count += 1;
  };
  addChip('', plan.source_terminal, 'meta-chip-terminal');
  addChip('Persona', plan.persona, 'meta-chip-persona');
  addChip('Harness', plan.harness, 'meta-chip-harness');
  const modelText = [String(plan.model || '').trim(), String(plan.effort || '').trim()].filter(Boolean).join(' · ');
  addChip(plan.model ? 'Model' : 'Effort', modelText, 'meta-chip-model');
  if (includeTime && plan.created_ms) {
    const date = new Date(plan.created_ms);
    if (!Number.isNaN(date.valueOf())) {
      const time = text('time', date.toLocaleString());
      time.dateTime = date.toISOString();
      container.append(time);
      count += 1;
    }
  }
  return count;
}
function renderPlanList() {
  const list=$('#plans-list');list.replaceChildren();const plans=centers.plans.filter(plan=>centers.planFilter==='all'||plan.status===centers.planFilter);if(!plans.length) {list.append(text('p',tr('plans.empty','No plans found in this view.'),'empty'));return;}
  for(const plan of plans) {
    const button=document.createElement('button');button.type='button';button.className='plan-row';button.setAttribute('data-status',plan.status||'pending');button.setAttribute('aria-expanded',String(plan.id===centers.selected));button.setAttribute('aria-controls','plan-detail');
    const title=text('strong',plan.title||tr('plans.untitled','Untitled plan'),'plan-row-title');
    const meta=document.createElement('div');meta.className='center-meta';meta.append(pill(plan.status),text('span',sourceName(plan),'center-source'));
    if(plan.created_ms) {const date=new Date(plan.created_ms);if(!Number.isNaN(date.valueOf())) {const time=text('time',date.toLocaleDateString());time.dateTime=date.toISOString();time.title=date.toLocaleString();meta.append(time);}}
    button.append(title,meta);
    const chips=document.createElement('div');chips.className='plan-row-chips';
    if(appendPlanMetaChips(chips,plan,{includeTime:false})>0) button.append(chips);
    const availableSections=Object.keys(viewNames).filter(key=>plan[`has_${key}`]);
    if(availableSections.length) {
      const sections=document.createElement('div');sections.className='plan-row-sections';
      for(const key of availableSections) sections.append(text('span',nice(key),'plan-section-badge'));
      button.append(sections);
    }
    button.onclick=action(()=>{if(centers.selected===plan.id){centers.selected=null;centers.detail=null;$('#plan-detail').replaceChildren(text('p',tr('plans.selectPrompt','Select a plan to review.')));renderPlanList();return;}return selectPlan(plan.id);});
    list.append(button);
  }
}
async function selectPlan(id) {centers.selected=id;renderPlanList();const detail=await api(`/api/plans/${encodeURIComponent(id)}`);if(centers.selected!==id)return;centers.detail=detail;centers.view='plan';renderPlanDetail();}
function renderPlanDetail() {
  const detail=centers.detail, container=$('#plan-detail');if(!detail)return;container.replaceChildren();
  const header=document.createElement('div');header.className='plan-detail-header';
  header.append(text('h3',detail.title||tr('plans.untitled','Untitled plan'),'plan-detail-title'));
  const headerActions=document.createElement('div');headerActions.className='button-row plan-detail-header-actions';
  if(detail.source_terminal)headerActions.append(sessionButton(detail));
  headerActions.append(centerButton(tr('btn.delete','Delete'),async()=>{if(!await confirmDeletion(`Delete ${detail.title||'this plan'}? This cannot be undone.`))return;await api(`/api/plans/${encodeURIComponent(detail.id)}`,'DELETE');centers.selected=null;centers.detail=null;container.replaceChildren(text('p',tr('plans.selectPrompt','Select a plan to review.')));await refreshPlans();},'danger'));
  header.append(headerActions);
  container.append(header);
  const meta=document.createElement('div');meta.className='center-meta plan-detail-meta';meta.append(pill(detail.status),text('span',sourceName(detail),'center-source'));
  appendPlanMetaChips(meta,detail,{includeTime:true});
  container.append(meta);
  if(detail.decision_note)container.append(text('p',`${tr('plans.decisionNote','Decision note')}: ${detail.decision_note}`,'center-reply'));
  const visibleKeys=Object.keys(viewNames).filter(key=>key==='plan'||Boolean(String(detail.views?.[key]?.content||'').trim()));
  if(!visibleKeys.includes(centers.view)) centers.view='plan';
  const tabs=document.createElement('div');tabs.className='plan-tabs';tabs.setAttribute('role','tablist');tabs.setAttribute('aria-label','Plan sections');
  for(const key of visibleKeys) {const label=viewNames[key];const button=text('button',tr(`plans.tab.${key}`,label));button.type='button';button.id=`plan-tab-${key}`;button.setAttribute('role','tab');button.setAttribute('aria-controls','plan-viewer');button.setAttribute('aria-selected',String(key===centers.view));button.tabIndex=key===centers.view?0:-1;if(key==='prompt')button.title='User Request / Απαίτηση Χρήστη';button.onclick=()=>{centers.view=key;renderPlanDetail();$(`#plan-tab-${key}`).focus();};button.onkeydown=e=>{if(!['ArrowLeft','ArrowRight'].includes(e.key))return;e.preventDefault();const next=visibleKeys[(visibleKeys.indexOf(key)+(e.key==='ArrowRight'?1:-1)+visibleKeys.length)%visibleKeys.length];centers.view=next;renderPlanDetail();$(`#plan-tab-${next}`).focus();};tabs.append(button);}
  container.append(tabs);
  const viewer=renderCenterMarkdown(detail.views?.[centers.view]?.content||tr('plans.sectionMissing','This section was not provided for this run.'));viewer.classList.add('reader');viewer.classList.add('plan-viewer-body');viewer.id='plan-viewer';viewer.setAttribute('role','tabpanel');viewer.setAttribute('aria-labelledby',`plan-tab-${centers.view}`);viewer.tabIndex=0;container.append(viewer);
  if(detail.artifacts?.length) {const links=document.createElement('div');links.className='artifact-links';links.append(text('h4',tr('plans.runArtifacts','Run artifacts')));for(const artifact of detail.artifacts) {if(!artifact.path)continue;links.append(centerButton(artifact.name||artifact.path,async()=>{const result=await api(`/api/runs/artifact?path=${encodeURIComponent(artifact.path)}`);viewer.classList.add('raw-preview');viewer.textContent=result.content||'This artifact is empty.';}));}container.append(links);}
  const actions=document.createElement('div');actions.className='decision-actions plan-action-footer';
  const note=document.createElement('textarea');note.id='plan-note';note.rows=2;note.placeholder=tr('plans.notePlaceholder','Write a freetext reply, comment, or revision notes...');note.setAttribute('aria-label','Plan freetext reply or feedback note');
  actions.append(note);
  const actionButtons=document.createElement('div');actionButtons.className='button-row plan-action-buttons';
  const sendReplyBtn=centerButton(tr('btn.sendReply','Send Reply'),async()=>{
    const value=note.value.trim();
    if(!value || !detail.source_terminal) return;
    sendReplyBtn.disabled=true;
    try {
      await api(`${path(detail.source_terminal)}/send`,'POST',{text:`Plan reply (${detail.title||'Untitled plan'}): ${value}`,force:false});
      note.value='';
      notice('Reply sent to session.');
    } finally {
      sendReplyBtn.disabled=!detail.source_terminal;
    }
  });
  sendReplyBtn.disabled=!detail.source_terminal;
  if(!detail.source_terminal) sendReplyBtn.title=tr('plans.noSourceTerminal','No source terminal attached to this plan');
  note.addEventListener('keydown',e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)&&detail.source_terminal&&note.value.trim()){e.preventDefault();sendReplyBtn.click();}});
  actionButtons.append(sendReplyBtn);
  for(const [label,decision] of [[tr('btn.approve','Approve'),'approve'],[tr('btn.requestChanges','Request Changes'),'request_changes'],[tr('btn.archive','Archive'),'archive']]) actionButtons.append(centerButton(label,async()=>{const result=await api(`/api/plans/${encodeURIComponent(detail.id)}/decide`,'POST',{decision,note:note.value});if(result.delivered===false && detail.source_terminal && decision!=='archive')notice('Decision recorded, but not delivered to the source session.');await refreshPlans();await selectPlan(detail.id);},decision==='approve'?'primary':''));
  actions.append(actionButtons);
  container.append(actions);
}
$('#plans-filters').onclick=e=>{const button=e.target.closest('[data-filter]');if(!button)return;centers.planFilter=button.dataset.filter;$$('#plans-filters [data-filter]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));renderPlanList();};
$('#plans-refresh').onclick=action(async()=>{await refreshPlans();if(centers.selected)await selectPlan(centers.selected);});
async function refreshReminders() {
  let result;
  try {
    result = await api('/api/reminders');
  } catch {
    return;
  }
  if (!Array.isArray(result)) return;
  const host = document.getElementById('reminders-list');
  if (!host) return;
  host.replaceChildren();
  for (const row of result) {
    const card = document.createElement('div');
    card.className = 'center-card';
    const decision = row.answer ? `answered: ${row.answer.text}` : row.state;
    const delivery = row.delivery?.state || 'not_requested';
    card.append(text('strong', `${row.kind} ${row.subject}`));
    card.append(text('div', `${decision} · delivery ${delivery}`));
    if (row.kind === 'idle_child_check') {
      card.append(text('code', `aihead core ergo answer-idle --run-id ${row.scope} --reminder ${row.id} --epoch ${row.epoch} --answer <keep|reusable|should_close|resumed|restarted|finished>`));
    }
    host.append(card);
  }
}
const agentChat = {messages: [], sessions: [], selected: '', renderedSelection: null, defaultSession: null, error: '', flight: null, flightForced: false, pendingForce: false, sending: false, key: '', seen: new Set(), openMenu: '', focusAfterRender: ''};
try {
  const stored = JSON.parse(localStorage.getItem('aihead.agentChat.seen') || '[]');
  if (Array.isArray(stored)) agentChat.seen = new Set(stored);
} catch { /* Storage can be unavailable in private browsing. */ }
function agentChatLiveMessages() {
  const active = new Set(agentChat.sessions.filter(session => session.live).map(session => session.id));
  return agentChat.messages.filter(message => active.has(message.session_id));
}
function agentChatBadge() {
  countBadge('#agent-chat-badge', agentChatLiveMessages().filter(message => !agentChat.seen.has(message.id)).length);
}
function markAgentChatRead() {
  agentChat.seen = new Set(agentChatLiveMessages().map(message => message.id));
  try { localStorage.setItem('aihead.agentChat.seen', JSON.stringify([...agentChat.seen])); } catch { /* Optional persistence. */ }
  agentChatBadge();
}
function agentChatTarget() {
  const targetId = agentChat.selected || agentChat.defaultSession;
  return agentChat.sessions.find(session => session.id === targetId && session.live);
}
function agentChatStatus(session) {
  const value = status(session);
  return text('span', value, `status ${value.replace(/[^a-z]/g,'')}`);
}
let agentChatMenuSeq = 0;
let agentChatChildren = new Map();
function agentChatTree(sessions) {
  const byAddress = new Map();
  for (const session of sessions) {
    const address = String(session.address || '');
    if (!byAddress.has(address)) byAddress.set(address, []);
    byAddress.get(address).push(session);
  }
  const roots = [];
  const children = new Map();
  for (const session of sessions) {
    const parentAddress = String(session.parent || '');
    if (!parentAddress) {roots.push(session); continue;}
    const matches = byAddress.get(parentAddress) || [];
    if (matches.length !== 1) {roots.push(session); continue;}
    const parent = matches[0];
    if (parent.id === session.id) {roots.push(session); continue;}
    if (!children.has(parent.id)) children.set(parent.id, []);
    children.get(parent.id).push(session);
  }
  return {roots, children};
}
function agentChatRoots(sessions, tree) {
  const {roots, children} = tree;
  const reachable = new Set();
  const visit = session => {
    if (!session || reachable.has(session.id)) return;
    reachable.add(session.id);
    for (const child of children.get(session.id) || []) visit(child);
  };
  for (const root of roots) visit(root);
  const all = [...roots];
  const byId = new Map(sessions.map(session => [session.id, session]));
  const parentOf = new Map();
  for (const [parentId, list] of children) {
    for (const child of list) parentOf.set(child.id, parentId);
  }
  // Sessions trapped in a parent cycle are promoted by cycle member so none are hidden.
  for (const session of sessions) {
    if (reachable.has(session.id)) continue;
    let cycleEntry = session;
    const chain = new Set();
    while (cycleEntry && !chain.has(cycleEntry.id)) {
      chain.add(cycleEntry.id);
      cycleEntry = byId.get(parentOf.get(cycleEntry.id)) || null;
    }
    const root = cycleEntry || session;
    all.push(root);
    visit(root);
  }
  return all.sort((a,b) => a.name.localeCompare(b.name));
}
function agentChatDescendantSelected(session, children) {
  const selected = agentChat.selected;
  if (!selected) return false;
  const seen = new Set([session.id]);
  const stack = [...(children.get(session.id) || [])];
  while (stack.length) {
    const child = stack.pop();
    if (!child || seen.has(child.id)) continue;
    seen.add(child.id);
    if (child.id === selected) return true;
    stack.push(...(children.get(child.id) || []));
  }
  return false;
}
function agentChatMenuItems(menu) {
  return menu ? [...menu.querySelectorAll('[role="menuitem"]:not(:disabled)')] : [];
}
function agentChatTabFor(sessionId) {
  const filters = $('#agent-chat-filters');
  if (!filters) return null;
  const button = [...filters.querySelectorAll('.agent-chat-tab > button[data-session-id]')]
    .find(candidate => candidate.dataset.sessionId === sessionId);
  return button?.parentElement || null;
}
function positionAgentChatMenu(sessionId) {
  if (typeof window === 'undefined') return;
  const tab = agentChatTabFor(sessionId);
  const caret = tab?.querySelector('.agent-chat-caret');
  const menu = tab?.querySelector('.agent-chat-menu');
  if (!caret || !menu) return;
  const rect = caret.getBoundingClientRect();
  menu.style.top = (rect.bottom + 6) + 'px';
  menu.style.left = rect.left + 'px';
  if (rect.left + menu.offsetWidth > window.innerWidth - 8) {
    menu.style.left = Math.max(8, window.innerWidth - menu.offsetWidth - 8) + 'px';
  }
  if (rect.bottom + 6 + menu.offsetHeight > window.innerHeight - 8) {
    menu.style.top = Math.max(8, rect.top - menu.offsetHeight - 6) + 'px';
  }
}
function openAgentChatMenu(sessionId, focusTarget = null) {
  agentChat.openMenu = sessionId;
  renderAgentChat();
  const tab = agentChatTabFor(sessionId);
  const items = agentChatMenuItems(tab?.querySelector('.agent-chat-menu'));
  if (focusTarget === 'first') items[0]?.focus();
  else if (focusTarget === 'last') items.at(-1)?.focus();
}
function closeAgentChatMenu({sessionId = '', restoreFocus = false} = {}) {
  if (!agentChat.openMenu) return;
  const targetId = sessionId || agentChat.openMenu;
  agentChat.openMenu = '';
  renderAgentChat();
  if (restoreFocus) agentChatTabFor(targetId)?.querySelector('.agent-chat-caret')?.focus();
}
function appendAgentChatMenuItems(menu, session, depth, ancestors, children) {
  for (const child of children.get(session.id) || []) {
    if (ancestors.has(child.id)) continue;
    const item = text('button', child.name);
    item.type = 'button';
    item.setAttribute('role', 'menuitem');
    item.dataset.sessionId = child.id;
    item.style.paddingLeft = `calc(${depth + 1} * 0.9rem)`;
    item.append(agentChatStatus(child));
    if (child.id === agentChat.selected) {
      item.classList.add('active');
      item.setAttribute('aria-current', 'true');
    } else if (agentChatDescendantSelected(child, children)) {
      item.classList.add('has-active');
    }
    item.onclick = () => {
      agentChat.selected = child.id;
      agentChat.openMenu = '';
      agentChat.focusAfterRender = child.id;
      renderAgentChat();
    };
    menu.append(item);
    const nextAncestors = new Set(ancestors);
    nextAncestors.add(child.id);
    appendAgentChatMenuItems(menu, child, depth + 1, nextAncestors, children);
  }
}
function renderAgentChatSession(session, depth, ancestors) {
  const button = text('button', session.name);
  button.type = 'button';
  button.dataset.sessionId = session.id;
  button.append(agentChatStatus(session));
  button.setAttribute('aria-pressed', String(session.id === agentChat.selected));
  button.onclick = () => {agentChat.selected = session.id; agentChat.openMenu = ''; renderAgentChat();};
  const children = agentChatChildren;
  if (!(children.get(session.id) || []).length) return button;
  const wrapper = document.createElement('div');
  wrapper.className = 'agent-chat-tab';
  wrapper.append(button);
  const menuId = `agent-chat-menu-${agentChatMenuSeq++}`;
  const open = agentChat.openMenu === session.id;
  const caret = text('button', '▾', 'agent-chat-caret');
  caret.type = 'button';
  caret.setAttribute('aria-haspopup', 'menu');
  caret.setAttribute('aria-expanded', String(open));
  caret.setAttribute('aria-controls', menuId);
  caret.setAttribute('aria-label', `Child sessions of ${session.name}`);
  if (agentChatDescendantSelected(session, children)) caret.classList.add('has-active');
  wrapper.append(caret);
  const menu = document.createElement('div');
  menu.id = menuId;
  menu.className = `agent-chat-menu${open ? ' open' : ''}`;
  menu.setAttribute('role', 'menu');
  menu.setAttribute('aria-label', `Child sessions of ${session.name}`);
  const nextAncestors = new Set(ancestors);
  nextAncestors.add(session.id);
  appendAgentChatMenuItems(menu, session, depth, nextAncestors, children);
  wrapper.append(menu);
  caret.onclick = event => {
    event.stopPropagation();
    if (agentChat.openMenu === session.id) closeAgentChatMenu({sessionId: session.id, restoreFocus: true});
    else openAgentChatMenu(session.id, 'first');
  };
  caret.onkeydown = event => {
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    event.preventDefault();
    event.stopPropagation();
    openAgentChatMenu(session.id, event.key === 'ArrowUp' ? 'last' : 'first');
  };
  menu.onkeydown = event => {
    const items = agentChatMenuItems(menu);
    if (!items.length) return;
    const idx = items.indexOf(document.activeElement);
    const current = idx < 0 ? (event.key === 'ArrowUp' ? items.length : -1) : idx;
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      items[(current + 1 + items.length) % items.length]?.focus();
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      items[(current - 1 + items.length) % items.length]?.focus();
    } else if (event.key === 'Home') {
      event.preventDefault();
      items[0]?.focus();
    } else if (event.key === 'End') {
      event.preventDefault();
      items.at(-1)?.focus();
    } else if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeAgentChatMenu({sessionId: session.id, restoreFocus: true});
    } else if (event.key === 'Tab') {
      closeAgentChatMenu({sessionId: session.id, restoreFocus: true});
    }
  };
  return wrapper;
}
function renderAgentChat() {
  const filters = $('#agent-chat-filters');
  const sessions = agentChat.sessions.filter(session => session.live).sort((a,b) => a.name.localeCompare(b.name));
  if (agentChat.selected && !sessions.some(session => session.id === agentChat.selected)) agentChat.selected = '';
  if (agentChat.openMenu && !sessions.some(session => session.id === agentChat.openMenu)) agentChat.openMenu = '';
  const tree = agentChatTree(sessions);
  agentChatChildren = tree.children;
  if (agentChat.openMenu && !(agentChatChildren.get(agentChat.openMenu) || []).length) agentChat.openMenu = '';
  const allButton = text('button', tr('agentChat.all', 'All'));
  allButton.type = 'button';
  allButton.dataset.sessionId = '';
  allButton.setAttribute('aria-pressed', String(agentChat.selected === ''));
  allButton.onclick = () => {agentChat.selected = ''; agentChat.openMenu = ''; renderAgentChat();};
  const prevFocus = document.activeElement;
  const prevOpenMenu = agentChat.openMenu;
  const prevFocusItemId = (prevOpenMenu && prevFocus && typeof prevFocus.closest === 'function' && prevFocus.closest('.agent-chat-menu.open')) ? String(prevFocus.dataset?.sessionId || '') : '';
  filters.replaceChildren(allButton, ...agentChatRoots(sessions, tree).map(root => renderAgentChatSession(root, 0, new Set())));
  if (agentChat.openMenu) positionAgentChatMenu(agentChat.openMenu);
  const list = $('#agent-chat-list');
  const previousScroll = list.scrollTop;
  const followLatest = agentChat.renderedSelection !== agentChat.selected ||
    list.scrollHeight - list.clientHeight - previousScroll <= 24;
  const anchor = !followLatest ? [...list.children].find(card =>
    card.dataset.messageId && card.offsetTop + card.offsetHeight > previousScroll) : null;
  const anchorOffset = anchor ? anchor.offsetTop - previousScroll : 0;
  const messages = agentChatLiveMessages()
    .filter(message => !agentChat.selected || message.session_id === agentChat.selected)
    .sort((a,b) => a.timestamp - b.timestamp || a.id.localeCompare(b.id));
  list.replaceChildren();
  for (const message of messages) {
    const card = document.createElement('article'); card.className = 'card agent-chat-message';
    card.dataset.messageId = message.id;
    const header = document.createElement('div'); header.className = 'center-meta agent-chat-message-header';
    const session = sessions.find(session => session.id === message.session_id);
    header.append(harnessIcon(message.harness), text('strong', message.session_name), agentChatStatus(session));
    const time = text('time', new Date(message.timestamp).toLocaleString());
    time.dateTime = new Date(message.timestamp).toISOString(); header.append(time);
    card.append(header);
    if (message.user_text) {
      const prompt = document.createElement('div'); prompt.className = 'agent-chat-prompt';
      prompt.append(text('strong',tr('agentChat.you','You')), renderCenterMarkdown(message.user_text)); card.append(prompt);
    }
    card.append(renderCenterMarkdown(message.text)); list.append(card);
  }
  const current = sessions.find(session => session.id === agentChat.selected);
  if (!messages.length) list.append(text('p', agentChat.error ? agentChat.error : (current?.live && !current.linked ? tr('agentChat.waitingTranscript','Waiting for a matching local transcript.') : tr('agentChat.empty','No completed responses yet.')), 'empty'));
  // Follow new replies when already at the bottom, or when changing sessions.
  // Readers browsing older messages keep their visible message on refresh.
  const restored = anchor ? [...list.children].find(card => card.dataset.messageId === anchor.dataset.messageId) : null;
  list.scrollTop = followLatest ? list.scrollHeight : restored ? restored.offsetTop - anchorOffset : previousScroll;
  agentChat.renderedSelection = agentChat.selected;
  const target = agentChatTarget();
  $('#agent-chat-target').textContent = `${tr('agentChat.replyTo','Reply to')}: ${target?.name || tr('agentChat.chooseSession','choose an active session')}`;
  $('#agent-chat-text').disabled = !target || agentChat.sending;
  $('#agent-chat-send').disabled = !target || agentChat.sending;
  const status = $('#agent-chat-status');
  status.textContent = agentChat.error;
  status.hidden = !agentChat.error;
  if (agentChat.focusAfterRender) {
    const targetId = agentChat.focusAfterRender;
    agentChat.focusAfterRender = '';
    const match = [...filters.querySelectorAll('button[data-session-id]')]
      .find(button => button.dataset.sessionId === targetId);
    if (match) {
      if (match.closest('.agent-chat-menu:not(.open)')) match.closest('.agent-chat-tab')?.querySelector('.agent-chat-caret')?.focus();
      else match.focus();
    }
  }
  if (prevOpenMenu && agentChat.openMenu === prevOpenMenu) {
    const tab = agentChatTabFor(prevOpenMenu);
    const items = agentChatMenuItems(tab?.querySelector('.agent-chat-menu'));
    const target = items.find(item => item.dataset.sessionId === prevFocusItemId) || items[0] || tab?.querySelector('.agent-chat-caret');
    target?.focus();
  }
}
async function refreshAgentChat(force = false) {
  if (agentChat.flight) {
    if (force && !agentChat.flightForced) agentChat.pendingForce = true;
    return agentChat.flight;
  }
  const gen = connectionGeneration;
  let nextForce = Boolean(force);
  let flight;
  flight = (async () => {
    try {
      do {
        const runForce = nextForce;
        agentChat.flightForced = runForce;
        agentChat.pendingForce = false;
        try {
          const data = await api(runForce ? '/api/agent-chat?refresh=true' : '/api/agent-chat');
          if (gen !== connectionGeneration) return;
          agentChat.messages = data.messages || [];
          agentChat.sessions = data.sessions || [];
          agentChat.defaultSession = data.default_session;
          agentChat.error = data.error || '';
          if (!$('#view-agent-chat').hidden) markAgentChatRead(); else agentChatBadge();
          const key = JSON.stringify(data);
          if (key !== agentChat.key) {agentChat.key = key; renderAgentChat();}
        } catch (error) {
          if (gen !== connectionGeneration) return;
          agentChat.key = '';
          agentChat.error = error.message;
          renderAgentChat();
        }
        nextForce = agentChat.pendingForce;
      } while (nextForce && gen === connectionGeneration);
    } finally {
      if (agentChat.flight === flight) {
        agentChat.flight = null;
        agentChat.flightForced = false;
        agentChat.pendingForce = false;
      }
    }
  })();
  agentChat.flight = flight;
  return flight;
}
$('#agent-chat-refresh').onclick = action(() => refreshAgentChat(true));
$('#agent-chat-text').addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault(); $('#agent-chat-form').requestSubmit();
  }
});
async function sendAgentChatMessage(value, target) {
  if (!target || agentChat.sending || !value.trim()) return false;
  agentChat.sending = true; renderAgentChat();
  try {
    await api('/api/agent-chat/send', 'POST', {session_id:target.id, text:value});
    notice(`Message sent to ${target.name}`);
    return true;
  } finally {agentChat.sending = false; renderAgentChat();}
}
$('#agent-chat-form').onsubmit = action(async event => {
  event.preventDefault();
  const input = $('#agent-chat-text');
  if (await sendAgentChatMessage(input.value, agentChatTarget())) {input.value = ''; input.focus();}
});
document.addEventListener('click', event => {
  if (!agentChat.openMenu) return;
  if (event.target?.closest?.('.agent-chat-tab')) return;
  closeAgentChatMenu();
});
function refreshCenters() {
  if (refreshCenters.flight) { refreshCenters.again = true; return refreshCenters.flight; }
  refreshCenters.flight = (async () => {
    try {
      do {
        refreshCenters.again = false;
        try {
          const [inboxResult] = await Promise.allSettled([refreshInbox(), refreshPlans(), refreshReminders()]);
          if(inboxResult.status==='rejected') notice(inboxResult.reason?.message ? `Inbox refresh failed: ${inboxResult.reason.message}` : 'Inbox refresh failed.');
        } catch (error) {
          if (!refreshCenters.again) throw error;
        }
      } while (refreshCenters.again);
    } finally {
      refreshCenters.flight = null;
    }
  })();
  return refreshCenters.flight;
}
$$('.navigation [role=tab]').forEach((tab,i,tabs)=>tab.addEventListener('keydown',e=>{if(!['ArrowLeft','ArrowRight'].includes(e.key))return;e.preventDefault();const next=tabs[(i+(e.key==='ArrowRight'?1:-1)+tabs.length)%tabs.length];switchView(next.dataset.view);next.focus();}));

function applyRoute(route) {
  if (route.view === 'system') {
    switchView('system', {subtab: route.subtab});
  } else if (route.view === 'settings') {
    switchView('settings');
    if (route.settingsTab) settingsController.switchTab(route.settingsTab);
  } else {
    switchView(route.view);
  }
}
window.addEventListener('hashchange', () => {
  const route = resolveInitialRoute();
  if (['system', 'settings', 'experts', 'crons', 'tasks'].includes(route.view)) applyRoute(route);
});
const CONN_STORAGE_KEY = 'cockpit.connectionId';
const MACHINE_STORAGE_KEY = 'cockpit.machineTarget';
let lastConnDialogOpener = null;

function slugifyConnectionId(raw) {
  const slug = String(raw || '').toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^[-_]+|[-_]+$/g, '');
  if (!slug) return `local-${Date.now().toString(36)}`;
  return /^[a-z0-9]/.test(slug) ? slug.slice(0, 64) : `c-${slug}`.slice(0, 64);
}
function formatConnectionTarget(conn) {
  if (!conn) return '';
  const parts = [];
  if (conn.kind === 'local') {
    parts.push('Local hc');
  } else if (conn.kind === 'wsl') {
    parts.push(`WSL: ${conn.distro || '—'}`);
    if (conn.user) parts.push(`user: ${conn.user}`);
  } else if (conn.kind === 'ssh') {
    const auth = conn.user ? `${conn.user}@` : '';
    const port = conn.port ? `:${conn.port}` : '';
    parts.push(`${auth}${conn.host || '—'}${port}`);
  } else if (conn.kind === 'command') {
    const cmd = Array.isArray(conn.command) ? conn.command.join(' ') : String(conn.command || '—');
    parts.push(cmd);
  }
  if (conn.session) parts.push(`session: ${conn.session}`);
  if (conn.remote_os_hint) parts.push(`os: ${conn.remote_os_hint}`);
  else if (conn.host_profile?.os) {
    const arch = conn.host_profile.arch ? `/${conn.host_profile.arch}` : '';
    parts.push(`${conn.host_profile.os}${arch}`);
  }
  return parts.join(' · ');
}
function formatConnectionErrorHint(errMsg, conn = null) {
  const msg = String(errMsg || '').trim();
  const lower = msg.toLowerCase();
  const hints = [];
  if (/permission denied|publickey|host key verification|authentication failed|passphrase|batchmode/.test(lower)) {
    hints.push('SSH uses non-interactive OpenSSH (BatchMode=yes). Ensure your key is loaded in ssh-agent and the host key is trusted.');
  }
  if (/hc[:\s].*not found|command not found|not recognized as an internal|no such file or directory.*hc/.test(lower)) {
    hints.push('Herdr Core (hc) was not found on the remote PATH. Install hc on the target host.');
  }
  if (/connection refused|unreachable|timed out|could not resolve|no route to host|name or service not known/.test(lower)) {
    hints.push('Verify the host is reachable and SSH/network access is available.');
  }
  if (/access is denied|elevated|conpty|win32/.test(lower) || (conn?.remote_os_hint === 'windows' && msg)) {
    hints.push('Windows OpenSSH tip: verify OpenSSH Server is running, hc.exe is on PATH, and match user elevation for admin sessions.');
  }
  return hints.join(' ');
}
function buildAddConnectionPayload(values) {
  const kind = String(values.kind || '').trim().toLowerCase();
  if (!['local', 'wsl', 'ssh', 'command'].includes(kind)) {
    throw Object.assign(new Error('Choose a valid connection kind.'), {field: 'conn-kind'});
  }
  const name = String(values.name || '').trim();
  const payload = {kind, test: Boolean(values.test)};
  if (name) payload.name = name;

  if (kind === 'ssh') {
    const host = String(values.ssh_host || '').trim();
    const user = String(values.ssh_user || '').trim();
    const portRaw = String(values.ssh_port ?? '').trim();
    const osHint = String(values.ssh_remote_os_hint || '').trim();
    const session = String(values.ssh_session || '').trim();
    if (!host) throw Object.assign(new Error('SSH host is required.'), {field: 'conn-ssh-host'});
    if (host.startsWith('-') || /\s/.test(host)) {
      throw Object.assign(new Error('SSH host must not start with "-" or contain spaces.'), {field: 'conn-ssh-host'});
    }
    if (user && (user.startsWith('-') || user.includes('@') || /\s/.test(user))) {
      throw Object.assign(new Error('SSH user must not start with "-", contain "@", or contain spaces.'), {field: 'conn-ssh-user'});
    }
    if (portRaw) {
      const port = Number(portRaw);
      if (!Number.isInteger(port) || port < 1 || port > 65535) {
        throw Object.assign(new Error('SSH port must be a whole number between 1 and 65535.'), {field: 'conn-ssh-port'});
      }
      payload.port = port;
    }
    if (session.startsWith('-')) {
      throw Object.assign(new Error('Session name must not start with "-".'), {field: 'conn-ssh-session'});
    }
    payload.host = host;
    if (user) payload.user = user;
    if (osHint) payload.remote_os_hint = osHint;
    if (session) payload.session = session;
  } else if (kind === 'wsl') {
    const distro = String(values.wsl_distro || '').trim();
    const user = String(values.wsl_user || '').trim();
    const session = String(values.wsl_session || '').trim();
    if (!distro) throw Object.assign(new Error('WSL distro is required (e.g. Ubuntu-24.04).'), {field: 'conn-wsl-distro'});
    if (distro.startsWith('-')) {
      throw Object.assign(new Error('WSL distro must not start with "-".'), {field: 'conn-wsl-distro'});
    }
    if (user && (user.startsWith('-') || user.includes('@') || /\s/.test(user))) {
      throw Object.assign(new Error('WSL user must not start with "-", contain "@", or contain spaces.'), {field: 'conn-wsl-user'});
    }
    if (session.startsWith('-')) {
      throw Object.assign(new Error('Session name must not start with "-".'), {field: 'conn-wsl-session'});
    }
    payload.distro = distro;
    if (user) payload.user = user;
    if (session) payload.session = session;
  } else if (kind === 'command') {
    const command = String(values.cmd_command || '').trim();
    const osHint = String(values.cmd_remote_os_hint || '').trim();
    const session = String(values.cmd_session || '').trim();
    if (!command) throw Object.assign(new Error('Custom command is required.'), {field: 'conn-cmd-command'});
    if (session.startsWith('-')) {
      throw Object.assign(new Error('Session name must not start with "-".'), {field: 'conn-cmd-session'});
    }
    payload.command = command;
    if (osHint) payload.remote_os_hint = osHint;
    if (session) payload.session = session;
  } else if (kind === 'local') {
    const session = String(values.local_session || '').trim();
    if (!session) throw Object.assign(new Error('Session name is required for an additional local connection.'), {field: 'conn-local-session'});
    if (session.startsWith('-')) {
      throw Object.assign(new Error('Session name must not start with "-".'), {field: 'conn-local-session'});
    }
    payload.id = slugifyConnectionId(`local-${session}`);
    payload.name = name || `Local (${session})`;
    payload.session = session;
  }
  return payload;
}
function loadSavedConnectionTarget() {
  const params = new URLSearchParams(location.search || '');
  let conn = (params.get('conn') || '').trim();
  let machine = (params.get('on') || '').trim();
  try {
    if (!conn) conn = (localStorage.getItem(CONN_STORAGE_KEY) || '').trim();
    if (!machine) machine = (localStorage.getItem(MACHINE_STORAGE_KEY) || '').trim();
  } catch { /* Storage may be unavailable. */ }
  state.conn = conn;
  state.machine = machine;
}
function persistConnectionTarget() {
  try {
    if (state.conn) localStorage.setItem(CONN_STORAGE_KEY, state.conn);
    else localStorage.removeItem(CONN_STORAGE_KEY);
    if (state.machine) localStorage.setItem(MACHINE_STORAGE_KEY, state.machine);
    else localStorage.removeItem(MACHINE_STORAGE_KEY);
  } catch { /* Storage may be unavailable. */ }
  try {
    const url = new URL(location.href);
    if (state.conn && state.conn !== 'local') url.searchParams.set('conn', state.conn);
    else url.searchParams.delete('conn');
    if (state.machine) url.searchParams.set('on', state.machine);
    else url.searchParams.delete('on');
    const next = `${url.pathname}${url.search}${url.hash}`;
    const current = `${location.pathname}${location.search}${location.hash}`;
    if (next !== current) history.replaceState(null, '', next);
  } catch { /* History API may be restricted. */ }
}
function setConnectionStatus(nextStatus, errorText = '') {
  const normalized = ['connected', 'connecting', 'error', 'disconnected'].includes(nextStatus) ? nextStatus : 'disconnected';
  state.connStatus = normalized;
  state.connError = errorText || '';
  const active = state.connections.find(c => c.id === state.conn);
  if (active) {
    active.status = normalized;
    if (errorText) active.last_error = errorText;
    else if (normalized === 'connected') active.last_error = null;
  }
  const dot = $('#conn-status-dot');
  const sr = $('#conn-status-sr');
  const labels = {
    connected: tr('conn.connected', 'Connected'),
    connecting: tr('conn.connecting', 'Connecting'),
    error: tr('conn.error', 'Connection error'),
    disconnected: tr('conn.disconnected', 'Disconnected'),
  };
  const titleText = errorText ? `${labels[normalized]}: ${errorText}` : labels[normalized];
  if (dot) {
    dot.className = `conn-dot is-${normalized}`;
    dot.title = titleText;
  }
  if (sr) sr.textContent = titleText;
}
function encodeConnectionOption(connId) {
  return `conn:${String(connId || '').trim()}`;
}
function encodePeerOption(machineName) {
  return `peer:${String(machineName || '').trim()}`;
}
function parseConnectionTargetValue(rawValue) {
  const value = String(rawValue || '');
  if (value.startsWith('peer:')) {
    return {type: 'peer', value: value.slice(5).trim()};
  }
  if (value.startsWith('conn:')) {
    return {type: 'conn', value: value.slice(5).trim()};
  }
  return {type: 'conn', value: value.trim()};
}
function machineEntryName(entry) {
  if (typeof entry === 'string') return entry.trim();
  return String(entry?.name || entry?.id || entry?.hostname || '').trim();
}
function machineEntryLabel(entry) {
  if (typeof entry === 'string') return entry.trim();
  const name = machineEntryName(entry);
  const meta = [entry?.os, entry?.status].filter(Boolean).join(', ');
  return meta ? `${name} (${meta})` : name;
}
function renderConnectionSwitcher() {
  const select = $('#conn-select');
  if (!select) return;
  const list = state.connections.length ? state.connections : [{id: state.conn || 'local', name: state.conn || 'Local', kind: 'local'}];
  const activeConn = list.find(c => c.id === state.conn) || list[0];
  const activeConnId = activeConn?.id || state.conn || 'local';
  const activeConnLabel = activeConn?.name || activeConnId;

  select.replaceChildren();
  for (const conn of list) {
    const suffix = conn.kind && conn.kind !== 'local' ? ` (${conn.kind.toUpperCase()})` : '';
    select.add(new Option(`${conn.name || conn.id}${suffix}`, encodeConnectionOption(conn.id)));
  }

  const peerEntries = [];
  const seenPeers = new Set();
  for (const peer of state.machines || []) {
    const name = machineEntryName(peer);
    if (!name || seenPeers.has(name)) continue;
    seenPeers.add(name);
    peerEntries.push({name, label: machineEntryLabel(peer)});
  }
  if (state.machine && !seenPeers.has(state.machine)) {
    seenPeers.add(state.machine);
    peerEntries.push({name: state.machine, label: state.machine});
  }
  if (peerEntries.length > 0) {
    const peerGroup = document.createElement('optgroup');
    peerGroup.label = `Peers (via ${activeConnLabel})`;
    for (const peer of peerEntries) {
      peerGroup.append(new Option(peer.label, encodePeerOption(peer.name)));
    }
    select.append(peerGroup);
  }

  if (state.machine && seenPeers.has(state.machine)) {
    select.value = encodePeerOption(state.machine);
  } else {
    select.value = encodeConnectionOption(activeConnId);
  }
  setConnectionStatus(state.connStatus, state.connError);
}
function setConnDialogFeedback({statusMsg = '', errorMsg = ''} = {}) {
  const statusEl = $('#conn-dialog-status');
  const errorEl = $('#conn-dialog-error');
  if (statusEl) {
    statusEl.textContent = statusMsg;
    statusEl.hidden = !statusMsg;
  }
  if (errorEl) {
    errorEl.textContent = errorMsg;
    errorEl.hidden = !errorMsg;
  }
}
function renderConnectionsModal() {
  const container = $('#conn-list');
  if (!container) return;
  container.replaceChildren();
  const list = state.connections || [];
  if (!list.length) {
    container.append(text('p', 'No saved connections.', 'settings-hint'));
    return;
  }
  for (const conn of list) {
    const isActive = conn.id === state.conn;
    const card = document.createElement('article');
    card.className = `conn-card${isActive ? ' is-active' : ''}`;
    card.dataset.connId = conn.id;

    const top = document.createElement('div');
    top.className = 'conn-card-top';
    const titleWrap = document.createElement('div');
    titleWrap.className = 'conn-card-title';
    const connState = isActive ? state.connStatus : (conn.status || 'disconnected');
    const dot = document.createElement('span');
    dot.className = `conn-dot is-${connState}`;
    dot.setAttribute('aria-hidden', 'true');
    titleWrap.append(
      dot,
      text('strong', conn.name || conn.id),
      text('span', conn.kind || 'local', `conn-kind-badge kind-${conn.kind || 'local'}`),
    );
    if (isActive) titleWrap.append(text('span', 'Active', 'chip good'));
    if (conn.ephemeral) titleWrap.append(text('span', 'CLI', 'chip muted'));
    const statusPill = text('span', connState, `conn-status-pill status-${connState}`);
    top.append(titleWrap, statusPill);
    card.append(top);

    const summary = formatConnectionTarget(conn);
    if (summary) card.append(text('div', summary, 'conn-card-target'));

    if (conn.last_error) {
      const hint = formatConnectionErrorHint(conn.last_error, conn);
      const errText = hint ? `${conn.last_error} — ${hint}` : conn.last_error;
      card.append(text('p', errText, 'conn-card-error'));
    }

    const actions = document.createElement('div');
    actions.className = 'conn-card-actions';

    const activateBtn = text('button', isActive ? 'Active' : 'Activate', isActive ? '' : 'primary');
    activateBtn.type = 'button';
    activateBtn.disabled = isActive;
    activateBtn.setAttribute('aria-label', isActive ? `${conn.name} is active` : `Activate connection ${conn.name}`);
    activateBtn.onclick = async () => {
      activateBtn.disabled = true;
      activateBtn.textContent = 'Activating...';
      setConnDialogFeedback({statusMsg: `Switching to ${conn.name}...`});
      try {
        await switchConnection(conn.id, {activateOnServer: true});
        setConnDialogFeedback({statusMsg: `Switched active connection to ${conn.name}.`});
      } catch (err) {
        const hint = formatConnectionErrorHint(err.message, conn);
        setConnDialogFeedback({errorMsg: hint ? `${err.message} — ${hint}` : err.message});
      } finally {
        renderConnectionsModal();
      }
    };
    actions.append(activateBtn);

    const testBtn = text('button', 'Test');
    testBtn.type = 'button';
    testBtn.setAttribute('aria-label', `Test connection ${conn.name}`);
    testBtn.onclick = async () => {
      testBtn.disabled = true;
      testBtn.textContent = 'Testing...';
      setConnDialogFeedback({statusMsg: `Testing ${conn.name}...`});
      try {
        const res = await api(`/api/connections/${encodeURIComponent(conn.id)}/test`, 'POST', {});
        if (res.connection) {
          const idx = state.connections.findIndex(c => c.id === conn.id);
          if (idx !== -1) state.connections[idx] = res.connection;
        }
        if (res.ok) {
          if (conn.id === state.conn) {
            setConnectionStatus('connected');
            if (Array.isArray(res.connection?.machines)) {
              state.machines = res.connection.machines;
              renderConnectionSwitcher();
            }
          }
          const osInfo = res.connection?.host_profile?.os ? ` (${res.connection.host_profile.os})` : '';
          setConnDialogFeedback({statusMsg: `Connected to ${conn.name}${osInfo}.`});
        } else {
          if (conn.id === state.conn) setConnectionStatus('error', res.error || 'Connection test failed');
          const hint = formatConnectionErrorHint(res.error, conn);
          setConnDialogFeedback({errorMsg: `${conn.name}: ${res.error || 'Connection test failed'}${hint ? ` — ${hint}` : ''}`});
        }
      } catch (err) {
        const hint = formatConnectionErrorHint(err.message, conn);
        setConnDialogFeedback({errorMsg: `${conn.name}: ${err.message}${hint ? ` — ${hint}` : ''}`});
      } finally {
        renderConnectionSwitcher();
        renderConnectionsModal();
      }
    };
    actions.append(testBtn);

    if (conn.id !== 'local' && conn.removable !== false && !conn.ephemeral) {
      const removeBtn = text('button', 'Remove', 'danger');
      removeBtn.type = 'button';
      removeBtn.setAttribute('aria-label', `Remove connection ${conn.name}`);
      removeBtn.onclick = async () => {
        if (!await confirmDeletion(`Remove saved connection "${conn.name}"?`)) return;
        removeBtn.disabled = true;
        setConnDialogFeedback({statusMsg: `Removing ${conn.name}...`});
        try {
          const wasActive = conn.id === state.conn;
          const res = await api(`/api/connections/${encodeURIComponent(conn.id)}`, 'DELETE');
          await refreshConnections();
          if (wasActive) {
            await switchConnection(res.active_id || 'local', {activateOnServer: false});
          }
          setConnDialogFeedback({statusMsg: `Removed connection ${conn.name}.`});
        } catch (err) {
          setConnDialogFeedback({errorMsg: err.message});
        } finally {
          renderConnectionSwitcher();
          renderConnectionsModal();
        }
      };
      actions.append(removeBtn);
    }

    card.append(actions);
    container.append(card);
  }
}
function syncConnKindFields() {
  const kind = $('#conn-kind')?.value || 'ssh';
  for (const k of ['ssh', 'wsl', 'command', 'local']) {
    const fs = $(`#conn-fields-${k}`);
    if (!fs) continue;
    const active = k === kind;
    fs.hidden = !active;
    fs.disabled = !active;
  }
  const winHint = $('#conn-win-ssh-hint');
  if (winHint) winHint.hidden = !(kind === 'ssh' && $('#conn-ssh-os')?.value === 'windows');
  setConnDialogFeedback({});
}
async function refreshConnections() {
  const data = await api('/api/connections');
  state.connections = data.connections || [];
  if (!state.conn || !state.connections.some(c => c.id === state.conn)) {
    state.conn = data.active_id || state.connections[0]?.id || 'local';
  }
  const active = state.connections.find(c => c.id === state.conn);
  if (active && active.status && state.connStatus === 'disconnected') {
    state.connStatus = active.status;
  }
  persistConnectionTarget();
  renderConnectionSwitcher();
  if ($('#connections-dialog')?.open) renderConnectionsModal();
  return data;
}
async function refreshMachines() {
  const gen = connectionGeneration;
  try {
    const data = await api('/api/machines');
    if (gen !== connectionGeneration) return;
    state.machines = Array.isArray(data.machines) ? data.machines : [];
    if (state.machine && !state.machines.some(m => machineEntryName(m) === state.machine)) {
      state.machine = '';
      persistConnectionTarget();
    }
    renderConnectionSwitcher();
    if (state.terminals.length) renderFleet();
  } catch {
    if (gen !== connectionGeneration) return;
    state.machines = [];
    renderConnectionSwitcher();
    if (state.terminals.length) renderFleet();
  }
}
function resetConnectionScopedState() {
  for (const view of state.views.values()) view.destroy();
  state.views.clear();
  state.terminals = [];
  state.selected = null;
  state.open = [];
  state.openedFinished.clear();
  state.panes = {left: [], right: []};
  state.active = {left: null, right: null};
  state.activePane = 'left';
  renderedPanesLayout = null;
  splitPaneRefs.left = null;
  splitPaneRefs.right = null;
  state.machines = [];
  state.machine = '';
  if (typeof fleetCollapsedHosts !== 'undefined') fleetCollapsedHosts.clear();
  centers.items = [];
  centers.plans = [];
  centers.selected = null;
  centers.detail = null;
  centers.inboxKey = '';
  centers.plansKey = '';
  inboxOpenState.clear();
  agentChat.messages = [];
  agentChat.sessions = [];
  agentChat.selected = '';
  agentChat.defaultSession = null;
  agentChat.error = '';
  agentChat.key = '';
  agentChat.flight = null;
  agentChat.flightForced = false;
  agentChat.pendingForce = false;
  hostHarnessesState.data = null;
  hostHarnessesState.jobs.clear();
  hostHarnessesState.prevStatus.clear();
  if (hostHarnessesState.pollTimer) {
    clearTimeout(hostHarnessesState.pollTimer);
    hostHarnessesState.pollTimer = null;
  }
  hideHarnessSyncBanner();
  state.experts = [];
  if (typeof expertsState !== 'undefined') {
    expertsState.items = [];
    expertsState.activeTag = '';
    expertsState.editingId = null;
  }
  if (typeof tasks !== 'undefined') {
    tasks.items = [];
    tasks.key = '';
  }
  if ($('#experts-editor-card')) $('#experts-editor-card').hidden = true;
  $('#view-experts .experts-layout')?.classList.remove('has-editor');
  terminalSkillCheck = null;
  if ($('#terminal-skills-warning')) $('#terminal-skills-warning').hidden = true;
  if ($('#event-list')) $('#event-list').replaceChildren();
  if ($('#plan-detail')) $('#plan-detail').replaceChildren(text('p', 'Select a plan to review.'));
  countBadge('#inbox-badge', 0);
  countBadge('#plans-badge', 0);
  countBadge('#agent-chat-badge', 0);
  countBadge('#tasks-badge', 0);
  renderFleet();
  renderTerminals();
  renderInbox();
  renderPlanList();
  renderAgentChat();
  if (typeof renderTasks === 'function') renderTasks();
  if (typeof renderExpertsTagFilters === 'function') renderExpertsTagFilters();
  if (typeof renderExpertsList === 'function') renderExpertsList();
  renderConnectionSwitcher();
}
async function switchConnection(connId, {activateOnServer = true} = {}) {
  const nextId = String(connId || '').trim();
  if (!nextId) return;
  connectionGeneration += 1;
  const gen = connectionGeneration;
  eventStream.stop();
  resetConnectionScopedState();
  state.conn = nextId;
  setConnectionStatus('connecting');
  persistConnectionTarget();
  renderConnectionSwitcher();
  if (activateOnServer) {
    await api(`/api/connections/${encodeURIComponent(nextId)}/activate`, 'POST', {});
    if (gen !== connectionGeneration) return;
  }
  await refreshConnections().catch(() => {});
  if (gen !== connectionGeneration) return;
  eventStream.restart();
  const active = state.connections.find(c => c.id === state.conn);
  notice(`Connected target: ${active?.name || state.conn}`);
  await Promise.allSettled([
    refreshMachines(),
    refreshFleet().then(health),
    refreshCenters(),
    refreshAgentChat(true),
    refreshTasks(),
    loadAihead(),
    templates(),
  ]);
  if (gen !== connectionGeneration) return;
  if (!$('#view-terminals')?.hidden) refreshTerminalSkillWarning();
  if (!$('#view-skills')?.hidden) {
    loadSkills();
    loadHostCapabilities(true).catch(() => {});
    loadRuns();
  }
  if (!$('#view-experts')?.hidden && typeof loadExpertsView === 'function') {
    loadExpertsView().catch(e => notice(e.message));
  }
  if (!$('#view-system')?.hidden) ensureSystemTabLoaded(systemState.activeTab).catch(() => {});
  if ($('#connections-dialog')?.open) renderConnectionsModal();
}
function resetMachineScopedState() {
  centers.items = [];
  centers.plans = [];
  centers.selected = null;
  centers.detail = null;
  centers.inboxKey = '';
  centers.plansKey = '';
  inboxOpenState.clear();
  agentChat.messages = [];
  agentChat.sessions = [];
  agentChat.selected = '';
  agentChat.defaultSession = null;
  agentChat.error = '';
  agentChat.key = '';
  agentChat.flight = null;
  agentChat.flightForced = false;
  agentChat.pendingForce = false;
  state.experts = [];
  if (typeof expertsState !== 'undefined') {
    expertsState.items = [];
    expertsState.activeTag = '';
    expertsState.editingId = null;
  }
  if (typeof tasks !== 'undefined') {
    tasks.items = [];
    tasks.key = '';
  }
  if ($('#experts-editor-card')) $('#experts-editor-card').hidden = true;
  $('#view-experts .experts-layout')?.classList.remove('has-editor');
  if ($('#plan-detail')) $('#plan-detail').replaceChildren(text('p', 'Select a plan to review.'));
  countBadge('#inbox-badge', 0);
  countBadge('#plans-badge', 0);
  countBadge('#agent-chat-badge', 0);
  countBadge('#tasks-badge', 0);
  renderInbox();
  renderPlanList();
  renderAgentChat();
  if (typeof renderTasks === 'function') renderTasks();
  if (typeof renderExpertsTagFilters === 'function') renderExpertsTagFilters();
  if (typeof renderExpertsList === 'function') renderExpertsList();
}
async function switchMachine(machineName) {
  connectionGeneration += 1;
  const gen = connectionGeneration;
  state.machine = String(machineName || '').trim();
  resetMachineScopedState();
  persistConnectionTarget();
  renderConnectionSwitcher();
  const active = state.connections.find(c => c.id === state.conn);
  notice(state.machine ? `Target host peer: ${state.machine}` : `Target host: ${active?.name || state.conn || 'Local'}`);
  terminalSkillCheck = null;
  await Promise.allSettled([
    api('/api/connections/machine', 'PUT', {machine: state.machine}).catch(() => {}),
    refreshCenters(),
    refreshAgentChat(true),
    refreshTasks(),
    typeof loadExpertsView === 'function' ? loadExpertsView() : Promise.resolve(),
  ]);
  if (gen !== connectionGeneration) return;
  if (!$('#view-terminals')?.hidden) refreshTerminalSkillWarning();
  if (!$('#view-skills')?.hidden) loadHostCapabilities(true).catch(e => notice(e.message));
  if (!$('#view-system')?.hidden && systemState.activeTab === 'harnesses') {
    loadHostHarnesses(true).catch(e => notice(e.message));
  }
}
async function selectConnectionTarget(rawValue) {
  const target = parseConnectionTargetValue(rawValue);
  if (target.type === 'peer') {
    if (target.value !== state.machine) {
      await switchMachine(target.value);
    }
    return;
  }
  if (!target.value) return;
  if (target.value !== state.conn) {
    await switchConnection(target.value, {activateOnServer: true});
  } else if (state.machine) {
    await switchMachine('');
  }
}
function openConnectionsDialog(opener = document.activeElement) {
  const dialog = $('#connections-dialog');
  if (!dialog) return;
  lastConnDialogOpener = opener;
  setConnDialogFeedback({});
  syncConnKindFields();
  renderConnectionsModal();
  dialog.showModal();
  $('#connections-dialog-close')?.focus();
  refreshConnections().catch(err => setConnDialogFeedback({errorMsg: err.message}));
}
$('#conn-manage-open')?.addEventListener('click', () => {
  closeFleetSettings();
  openConnectionsDialog($('#fleet-settings-toggle'));
});
$('#connections-dialog')?.addEventListener('close', () => {
  const fallback = $('#fleet-settings-toggle') || $('#conn-manage-open');
  const target = lastConnDialogOpener?.isConnected ? lastConnDialogOpener : fallback;
  target?.focus?.();
});
$('#conn-refresh-list')?.addEventListener('click', action(async () => {
  setConnDialogFeedback({statusMsg: 'Refreshing connections...'});
  await refreshConnections();
  setConnDialogFeedback({});
}));
$('#conn-select')?.addEventListener('change', action(async e => {
  await selectConnectionTarget(e.currentTarget.value);
}));
$('#conn-kind')?.addEventListener('change', syncConnKindFields);
$('#conn-ssh-os')?.addEventListener('change', () => {
  const winHint = $('#conn-win-ssh-hint');
  if (winHint) winHint.hidden = $('#conn-ssh-os').value !== 'windows';
});
$('#conn-add-form')?.addEventListener('submit', async e => {
  e.preventDefault();
  const form = e.currentTarget;
  const submit = $('#conn-add-submit');
  setConnDialogFeedback({});
  let payload;
  try {
    payload = buildAddConnectionPayload({
      kind: form.elements.kind.value,
      name: form.elements.name.value,
      ssh_host: form.elements.ssh_host.value,
      ssh_user: form.elements.ssh_user.value,
      ssh_port: form.elements.ssh_port.value,
      ssh_remote_os_hint: form.elements.ssh_remote_os_hint.value,
      ssh_session: form.elements.ssh_session.value,
      wsl_distro: form.elements.wsl_distro.value,
      wsl_user: form.elements.wsl_user.value,
      wsl_session: form.elements.wsl_session.value,
      cmd_command: form.elements.cmd_command.value,
      cmd_remote_os_hint: form.elements.cmd_remote_os_hint.value,
      cmd_session: form.elements.cmd_session.value,
      local_session: form.elements.local_session.value,
      test: form.elements.test.checked,
    });
  } catch (err) {
    setConnDialogFeedback({errorMsg: err.message});
    if (err.field) $(`#${err.field}`)?.focus();
    return;
  }
  const prevLabel = submit.textContent;
  submit.disabled = true;
  submit.textContent = payload.test ? 'Adding & testing...' : 'Adding...';
  setConnDialogFeedback({statusMsg: payload.test ? 'Saving and testing connection...' : 'Saving connection...'});
  try {
    const res = await api('/api/connections', 'POST', payload);
    const added = res.connection;
    form.reset();
    syncConnKindFields();
    await refreshConnections();
    if (res.test && !res.test.ok) {
      const hint = formatConnectionErrorHint(res.test.error, added);
      setConnDialogFeedback({
        statusMsg: `Saved "${added?.name || payload.name || payload.kind}", but connection test failed.`,
        errorMsg: `${res.test.error || 'Connection test failed'}${hint ? ` — ${hint}` : ''}`,
      });
    } else if (res.test && res.test.ok) {
      setConnDialogFeedback({statusMsg: `Added and verified "${added?.name || added?.id}".`});
    } else {
      setConnDialogFeedback({statusMsg: `Added connection "${added?.name || added?.id}".`});
    }
  } catch (err) {
    const hint = formatConnectionErrorHint(err.message, payload);
    setConnDialogFeedback({errorMsg: hint ? `${err.message} — ${hint}` : err.message});
  } finally {
    submit.disabled = false;
    submit.textContent = prevLabel;
  }
});

async function bootstrapCockpit() {
  setupViews();
  loadSavedConnectionTarget();
  syncConnKindFields();
  try {
    const connData = await refreshConnections();
    const serverMachine = typeof connData?.active_machine === 'string' ? connData.active_machine.trim() : '';
    if (!state.machine && serverMachine && (!connData?.active_id || state.conn === connData.active_id)) {
      state.machine = serverMachine;
      persistConnectionTarget();
      renderConnectionSwitcher();
    }
  } catch {
    state.conn = state.conn || 'local';
    renderConnectionSwitcher();
  }
  await refreshMachines();
  populateHarnesses().catch(e => notice(e.message));
  loadAihead();
  refreshSTTStatus();
  applyRoute(resolveInitialRoute());
  refreshFleet().then(health).catch(e => notice(e.message));
  loadRuns();
  templates();
  stream();
  refreshCenters();
  refreshAgentChat();
  refreshTasks().catch(() => {});
  setInterval(() => {
    refreshFleet().then(health).catch(() => {});
    refreshCenters();
    refreshAgentChat();
    if (!$('#view-crons')?.hidden) refreshCrons().catch(() => {});
    if (!$('#view-tasks')?.hidden) refreshTasks().catch(() => {});
  }, 15000);
}
bootstrapCockpit();

// --- Experts Library (Settings -> Experts) ---
const expertsState = {
  items: [],
  search: '',
  activeTag: '',
  editingId: null,
  slugManual: false,
  importPreview: null,
  importFilename: '',
};

function slugifyExpertNameJs(name) {
  let slug = String(name || '').toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^[-_]+|[-_]+$/g, '');
  if (!slug) return '';
  if (!/^[a-z0-9]/.test(slug)) slug = `e-${slug}`;
  return slug.slice(0, 64).replace(/[-_]+$/g, '');
}

function setExpertsStatus(message = '') {
  const el = $('#experts-status');
  if (!el) return;
  el.textContent = message;
  el.hidden = !message;
}

function setExpertsError(message = '') {
  const el = $('#experts-error');
  if (!el) return;
  el.textContent = message;
  el.hidden = !message;
}

function setExpertsEditorError(message = '') {
  const el = $('#experts-editor-error');
  if (!el) return;
  el.textContent = message;
  el.hidden = !message;
}

function setExpertsImportError(message = '') {
  const el = $('#experts-import-error');
  if (!el) return;
  el.textContent = message;
  el.hidden = !message;
}

function updateExpertEditorEffort() {
  const harnessEl = $('#expert-field-harness');
  const effortEl = $('#expert-field-effort');
  const hintEl = $('#expert-field-effort-hint');
  if (!harnessEl || !effortEl) return;
  const kind = harnessEl.value;
  const info = kind ? state.harnesses?.[kind] : null;
  const supported = !kind || !info || Boolean(info.effort_flag || info.prompt_effort);
  effortEl.disabled = !supported;
  if (hintEl) hintEl.hidden = supported;
  if (!supported) effortEl.value = '';
}

function syncExpertEditorCustomModel() {
  const select = $('#expert-field-model-select');
  const wrap = $('#expert-field-model-custom-wrap');
  const input = $('#expert-field-model-custom');
  if (!select || !wrap || !input) return;
  const isCustom = select.value === '__custom__';
  wrap.hidden = !isCustom;
  input.disabled = !isCustom;
  if (!isCustom) input.value = '';
}

function updateExpertEditorModels({preferredModel = '', preserveSelection = false} = {}) {
  const harnessEl = $('#expert-field-harness');
  const select = $('#expert-field-model-select');
  const customInput = $('#expert-field-model-custom');
  if (!harnessEl || !select) return;
  const harness = harnessEl.value;
  const raw = harness ? (state.models?.[harness] || []) : [];
  const models = (Array.isArray(raw) ? raw : Object.keys(raw))
    .map(item => (typeof item === 'string' ? item : (item?.model || item?.id)))
    .filter(Boolean);
  const prevValue = preserveSelection ? select.value : '';
  const prevCustom = preserveSelection ? (customInput?.value || '') : '';
  select.replaceChildren(new Option('Default / Auto', ''));
  const seen = new Set();
  for (const model of models) {
    if (seen.has(model)) continue;
    seen.add(model);
    select.add(new Option(model, model));
  }
  if (preferredModel && !seen.has(preferredModel)) {
    select.add(new Option(preferredModel, preferredModel));
    seen.add(preferredModel);
  }
  select.add(new Option('Custom model...', '__custom__'));
  if (preserveSelection && prevValue && (prevValue === '__custom__' || seen.has(prevValue))) {
    select.value = prevValue;
  } else if (preferredModel && seen.has(preferredModel)) {
    select.value = preferredModel;
  } else {
    select.value = '';
  }
  if (customInput) customInput.value = select.value === '__custom__' ? prevCustom : '';
  syncExpertEditorCustomModel();
}

function renderExpertsTagFilters() {
  const container = $('#experts-tag-filters');
  if (!container) return;
  const tags = new Set();
  for (const item of expertsState.items) {
    for (const tag of (item.tags || [])) tags.add(tag);
  }
  const sorted = [...tags].sort();
  if (expertsState.activeTag && !tags.has(expertsState.activeTag)) {
    expertsState.activeTag = '';
  }
  container.replaceChildren();
  if (!sorted.length) return;
  const allBtn = text('button', 'All tags');
  allBtn.type = 'button';
  allBtn.setAttribute('aria-pressed', String(!expertsState.activeTag));
  allBtn.onclick = () => { expertsState.activeTag = ''; renderExpertsTagFilters(); renderExpertsList(); };
  container.append(allBtn);
  for (const tag of sorted) {
    const btn = text('button', `#${tag}`);
    btn.type = 'button';
    btn.setAttribute('aria-pressed', String(expertsState.activeTag === tag));
    btn.onclick = () => {
      expertsState.activeTag = expertsState.activeTag === tag ? '' : tag;
      renderExpertsTagFilters();
      renderExpertsList();
    };
    container.append(btn);
  }
}

function filteredExperts() {
  const q = expertsState.search.trim().toLowerCase();
  const tag = expertsState.activeTag;
  return expertsState.items.filter(item => {
    if (tag && !(item.tags || []).includes(tag)) return false;
    if (!q) return true;
    return (
      String(item.name || '').toLowerCase().includes(q)
      || String(item.id || '').toLowerCase().includes(q)
      || String(item.description || '').toLowerCase().includes(q)
      || String(item.harness || '').toLowerCase().includes(q)
      || String(item.model || '').toLowerCase().includes(q)
      || (item.tags || []).some(t => String(t).toLowerCase().includes(q))
    );
  });
}

function formatExpertUpdated(iso) {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    if (!Number.isNaN(d.getTime())) return d.toLocaleString();
  } catch { /* ignore */ }
  return String(iso);
}

function triggerBlobDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function exportExpertsDownload({id = null} = {}) {
  setExpertsError('');
  const rawUrl = id
    ? `/api/experts/export?ids=${encodeURIComponent(id)}&format=md`
    : '/api/experts/export?format=json';
  const url = decorateApiRequest(rawUrl, 'GET').url;
  const fallbackName = id ? `${id}.md` : 'aihead-experts.json';
  const resp = await fetch(url, {signal: AbortSignal.timeout(apiTimeoutMs)});
  if (!resp.ok) {
    let msg = `${resp.status} ${resp.statusText}`;
    try {
      const errData = await resp.json();
      msg = typeof errData.error === 'string' ? errData.error : (errData.error?.message || msg);
    } catch { /* ignore */ }
    throw new Error(msg);
  }
  const cd = resp.headers.get('content-disposition') || '';
  const match = /filename="([^"]+)"/.exec(cd);
  const filename = match ? match[1] : fallbackName;
  const blob = await resp.blob();
  triggerBlobDownload(blob, filename);
  setExpertsStatus(id ? `Exported ${filename}.` : `Exported all experts to ${filename}.`);
}

function closeExpertEditor() {
  const card = $('#experts-editor-card');
  const layout = $('#view-experts .experts-layout');
  expertsState.editingId = null;
  if (card) card.hidden = true;
  layout?.classList.remove('has-editor');
  setExpertsEditorError('');
  renderExpertsList();
}

async function openExpertEditor({mode = 'create', expert = null} = {}) {
  const card = $('#experts-editor-card');
  const layout = $('#view-experts .experts-layout');
  const form = $('#experts-form');
  if (!card || !form) return;
  setExpertsEditorError('');
  setExpertsError('');

  let fullExpert = expert;
  if (expert && (mode === 'edit' || mode === 'duplicate') && typeof expert.instructions !== 'string') {
    fullExpert = await api(`/api/experts/${encodeURIComponent(expert.id)}`);
  }

  if (!Object.keys(state.harnesses || {}).length) {
    await populateHarnesses().catch(() => {});
  }
  if (!Object.keys(state.models || {}).length) {
    await loadLauncherData().catch(() => {});
  }

  form.reset();
  const idInput = $('#expert-field-id');
  const titleEl = $('#experts-editor-title');
  const saveBtn = $('#experts-editor-save');

  if (mode === 'edit' && fullExpert) {
    expertsState.editingId = fullExpert.id;
    expertsState.slugManual = true;
    titleEl.textContent = `Edit Expert: ${fullExpert.name}`;
    saveBtn.textContent = 'Save Changes';
    $('#expert-field-name').value = fullExpert.name || '';
    idInput.value = fullExpert.id || '';
    idInput.readOnly = true;
    idInput.disabled = true;
    $('#expert-field-description').value = fullExpert.description || '';
    $('#expert-field-harness').value = fullExpert.harness || '';
    $('#expert-field-effort').value = fullExpert.effort || '';
    $('#expert-field-tags').value = (fullExpert.tags || []).join(', ');
    $('#expert-field-instructions').value = fullExpert.instructions || '';
    updateExpertEditorEffort();
    updateExpertEditorModels({preferredModel: fullExpert.model || ''});
  } else if (mode === 'duplicate' && fullExpert) {
    expertsState.editingId = null;
    expertsState.slugManual = true;
    const occupied = new Set(expertsState.items.map(item => item.id));
    let copySlug = `${fullExpert.id}-copy`.slice(0, 64).replace(/[-_]+$/g, '');
    let n = 2;
    while (occupied.has(copySlug)) {
      const suffix = `-copy-${n++}`;
      copySlug = `${fullExpert.id.slice(0, 64 - suffix.length).replace(/[-_]+$/g, '')}${suffix}`;
    }
    titleEl.textContent = `Duplicate Expert: ${fullExpert.name}`;
    saveBtn.textContent = 'Create Copy';
    $('#expert-field-name').value = `${fullExpert.name} (Copy)`;
    idInput.value = copySlug;
    idInput.readOnly = false;
    idInput.disabled = false;
    $('#expert-field-description').value = fullExpert.description || '';
    $('#expert-field-harness').value = fullExpert.harness || '';
    $('#expert-field-effort').value = fullExpert.effort || '';
    $('#expert-field-tags').value = (fullExpert.tags || []).join(', ');
    $('#expert-field-instructions').value = fullExpert.instructions || '';
    updateExpertEditorEffort();
    updateExpertEditorModels({preferredModel: fullExpert.model || ''});
  } else {
    expertsState.editingId = null;
    expertsState.slugManual = false;
    titleEl.textContent = 'New Expert';
    saveBtn.textContent = 'Create Expert';
    idInput.value = '';
    idInput.readOnly = false;
    idInput.disabled = false;
    updateExpertEditorEffort();
    updateExpertEditorModels();
  }

  card.hidden = false;
  layout?.classList.add('has-editor');
  renderExpertsList();
  $('#expert-field-name').focus();
}

function renderExpertsList() {
  const list = $('#experts-list');
  if (!list) return;
  const items = filteredExperts();
  list.replaceChildren();
  if (!expertsState.items.length) {
    const empty = document.createElement('article');
    empty.className = 'card experts-empty-card';
    empty.append(
      text('h3', 'No experts yet'),
      text('p', 'Create your first reusable Expert specialist with Markdown instructions and optional default harness, model, and effort.', 'settings-hint'),
    );
    const cta = text('button', '+ Create your first Expert', 'primary');
    cta.type = 'button';
    cta.onclick = action(() => openExpertEditor({mode: 'create'}));
    empty.append(cta);
    list.append(empty);
    return;
  }
  if (!items.length) {
    const empty = document.createElement('article');
    empty.className = 'card experts-empty-card';
    empty.append(
      text('h3', 'No matching experts'),
      text('p', 'Try clearing the search box or tag filter.', 'settings-hint'),
    );
    const clearBtn = text('button', 'Clear filters');
    clearBtn.type = 'button';
    clearBtn.onclick = () => {
      expertsState.search = '';
      expertsState.activeTag = '';
      const searchEl = $('#experts-search');
      if (searchEl) searchEl.value = '';
      renderExpertsTagFilters();
      renderExpertsList();
    };
    empty.append(clearBtn);
    list.append(empty);
    return;
  }

  for (const exp of items) {
    const card = document.createElement('article');
    card.className = `expert-card${expertsState.editingId === exp.id ? ' is-editing' : ''}`;
    card.dataset.expertId = exp.id;

    const head = document.createElement('div');
    head.className = 'expert-card-head';
    const titleWrap = document.createElement('div');
    titleWrap.className = 'expert-card-title';
    titleWrap.append(text('strong', exp.name), text('code', exp.id, 'expert-card-slug'));
    head.append(titleWrap);
    if (exp.updated_at) {
      head.append(text('span', `Updated ${formatExpertUpdated(exp.updated_at)}`, 'expert-card-updated'));
    }
    card.append(head);

    if (exp.description) {
      card.append(text('p', exp.description, 'expert-card-desc'));
    }

    const meta = document.createElement('div');
    meta.className = 'expert-card-meta';
    if (exp.harness) meta.append(text('span', `harness: ${exp.harness}`, 'expert-badge'));
    if (exp.model) meta.append(text('span', `model: ${exp.model}`, 'expert-badge'));
    if (exp.effort) meta.append(text('span', `effort: ${exp.effort}`, 'expert-badge'));
    if (!exp.harness && !exp.model && !exp.effort) {
      meta.append(text('span', 'defaults: auto', 'expert-badge'));
    }
    for (const tag of (exp.tags || [])) {
      meta.append(text('span', `#${tag}`, 'expert-badge is-tag'));
    }
    card.append(meta);

    const actions = document.createElement('div');
    actions.className = 'expert-card-actions';

    const launchBtn = text('button', 'Launch', 'primary');
    launchBtn.type = 'button';
    launchBtn.setAttribute('aria-label', `Launch expert ${exp.name}`);
    launchBtn.onclick = action(() => openLauncher({expertId: exp.id}));

    const editBtn = text('button', 'Edit');
    editBtn.type = 'button';
    editBtn.setAttribute('aria-label', `Edit expert ${exp.name}`);
    editBtn.onclick = action(() => openExpertEditor({mode: 'edit', expert: exp}));

    const dupBtn = text('button', 'Duplicate');
    dupBtn.type = 'button';
    dupBtn.setAttribute('aria-label', `Duplicate expert ${exp.name}`);
    dupBtn.onclick = action(() => openExpertEditor({mode: 'duplicate', expert: exp}));

    const expBtn = text('button', 'Export .md');
    expBtn.type = 'button';
    expBtn.setAttribute('aria-label', `Export expert ${exp.name} as Markdown`);
    expBtn.onclick = action(() => exportExpertsDownload({id: exp.id}));

    const delBtn = text('button', 'Delete', 'danger');
    delBtn.type = 'button';
    delBtn.setAttribute('aria-label', `Delete expert ${exp.name}`);
    delBtn.onclick = action(async () => {
      const ok = await confirmDeletion(`Delete expert "${exp.name}" (${exp.id})? This permanently removes ${exp.id}.md.`);
      if (!ok) return;
      await api(`/api/experts/${encodeURIComponent(exp.id)}`, 'DELETE');
      if (expertsState.editingId === exp.id) closeExpertEditor();
      setExpertsStatus(`Deleted expert "${exp.name}" (${exp.id}).`);
      await loadExpertsView({preserveStatus: true});
    });

    actions.append(launchBtn, editBtn, dupBtn, expBtn, delBtn);
    card.append(actions);
    list.append(card);
  }
}

async function loadExpertsView({preserveStatus = false} = {}) {
  const gen = connectionGeneration;
  setExpertsError('');
  if (!preserveStatus) setExpertsStatus('');
  const [data] = await Promise.all([
    api('/api/experts'),
    Object.keys(state.harnesses || {}).length ? Promise.resolve() : populateHarnesses().catch(() => {}),
    Object.keys(state.models || {}).length ? Promise.resolve() : loadLauncherData().catch(() => {}),
  ]);
  if (gen !== connectionGeneration) return;
  expertsState.items = Array.isArray(data.experts) ? data.experts : [];
  state.experts = expertsState.items;
  renderExpertsTagFilters();
  renderExpertsList();
}

function buildExpertsImportPayload({dryRun}) {
  const raw = String($('#experts-import-text')?.value || '').trim();
  if (!raw) throw new Error('Select a .md / .json file or paste content to import.');
  const conflict = $('#experts-import-conflict')?.value || 'skip';
  const filename = expertsState.importFilename.toLowerCase();
  const looksJson = filename.endsWith('.json') || raw.startsWith('{') || raw.startsWith('[');
  if (looksJson && !raw.startsWith('---')) {
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (err) {
      throw new Error(`Invalid JSON content: ${err.message}`);
    }
    if (Array.isArray(parsed)) {
      return {format: 'json', experts: parsed, conflict, dry_run: dryRun};
    }
    if (parsed && typeof parsed === 'object') {
      return {...parsed, conflict, dry_run: dryRun};
    }
    throw new Error('JSON import must be an object or array of experts.');
  }
  return {format: 'md', content: raw, conflict, dry_run: dryRun};
}

function clearExpertsImportPreview() {
  expertsState.importPreview = null;
  const preview = $('#experts-import-preview');
  const commitBtn = $('#experts-import-commit-btn');
  if (preview) preview.hidden = true;
  if (commitBtn) commitBtn.disabled = true;
}

function renderExpertsImportPreview(result) {
  expertsState.importPreview = result;
  const preview = $('#experts-import-preview');
  const summaryEl = $('#experts-import-summary');
  const tbody = $('#experts-import-preview-body');
  const commitBtn = $('#experts-import-commit-btn');
  if (!preview || !summaryEl || !tbody || !commitBtn) return;

  const s = result.summary || {};
  summaryEl.replaceChildren();
  for (const key of ['create', 'overwrite', 'rename', 'skip', 'error']) {
    const count = Number(s[key] || 0);
    if (count > 0 || key === 'create') {
      summaryEl.append(text('span', `${key}: ${count}`, `experts-action-pill action-${key}`));
    }
  }

  tbody.replaceChildren();
  const items = Array.isArray(result.items) ? result.items : [];
  for (const item of items) {
    const tr = document.createElement('tr');
    const actionCell = document.createElement('td');
    actionCell.append(text('span', item.action || 'unknown', `experts-action-pill action-${item.action || 'skip'}`));
    tr.append(
      text('td', item.id || '—'),
      text('td', item.resolved_id || '—'),
      text('td', item.name || '—'),
      actionCell,
      text('td', item.error || (item.action === 'rename' ? `Renamed to ${item.resolved_id}` : '')),
    );
    tbody.append(tr);
  }

  const actionable = Number(s.create || 0) + Number(s.overwrite || 0) + Number(s.rename || 0);
  const errors = Number(s.error || 0);
  commitBtn.disabled = items.length === 0 || (actionable === 0 && errors > 0);
  preview.hidden = false;
}

function openExpertsImportDialog() {
  setExpertsImportError('');
  expertsState.importFilename = '';
  const fileEl = $('#experts-import-file');
  const textEl = $('#experts-import-text');
  const conflictEl = $('#experts-import-conflict');
  if (fileEl) fileEl.value = '';
  if (textEl) textEl.value = '';
  if (conflictEl) conflictEl.value = 'skip';
  clearExpertsImportPreview();
  openDialog('#experts-import-dialog');
}

function bindExpertsView() {
  $('#experts-new')?.addEventListener('click', action(() => openExpertEditor({mode: 'create'})));
  $('#experts-refresh')?.addEventListener('click', action(async () => {
    await loadExpertsView();
    setExpertsStatus('Experts library refreshed.');
  }));
  $('#experts-export-all')?.addEventListener('click', action(() => exportExpertsDownload()));
  $('#experts-import-open')?.addEventListener('click', () => openExpertsImportDialog());
  $('#experts-search')?.addEventListener('input', e => {
    expertsState.search = e.currentTarget.value;
    renderExpertsList();
  });
  $('#experts-editor-close')?.addEventListener('click', closeExpertEditor);
  $('#experts-editor-cancel')?.addEventListener('click', closeExpertEditor);
  $('#expert-field-name')?.addEventListener('input', e => {
    if (!expertsState.editingId && !expertsState.slugManual) {
      const idEl = $('#expert-field-id');
      if (idEl) idEl.value = slugifyExpertNameJs(e.currentTarget.value);
    }
  });
  $('#expert-field-id')?.addEventListener('input', e => {
    expertsState.slugManual = e.currentTarget.value.trim().length > 0;
  });
  $('#expert-field-harness')?.addEventListener('change', () => {
    updateExpertEditorEffort();
    updateExpertEditorModels();
  });
  $('#expert-field-model-select')?.addEventListener('change', syncExpertEditorCustomModel);

  $('#experts-form')?.addEventListener('submit', async e => {
    e.preventDefault();
    setExpertsEditorError('');
    const saveBtn = $('#experts-editor-save');
    const name = String($('#expert-field-name')?.value || '').trim();
    const id = String($('#expert-field-id')?.value || '').trim();
    const description = String($('#expert-field-description')?.value || '').trim();
    const harness = String($('#expert-field-harness')?.value || '').trim() || null;
    const modelSel = $('#expert-field-model-select')?.value || '';
    const model = (modelSel === '__custom__'
      ? String($('#expert-field-model-custom')?.value || '').trim()
      : modelSel.trim()) || null;
    const effortEl = $('#expert-field-effort');
    const effort = (!effortEl?.disabled && effortEl?.value) ? effortEl.value : null;
    const rawTags = String($('#expert-field-tags')?.value || '');
    const tags = rawTags.split(',').map(t => t.trim()).filter(Boolean);
    const instructions = String($('#expert-field-instructions')?.value || '');

    if (!name) { setExpertsEditorError('Name is required.'); return; }
    if (!instructions.trim()) { setExpertsEditorError('Markdown instructions are required.'); return; }

    const payload = {name, description, harness, model, effort, tags, instructions};
    if (!expertsState.editingId && id) payload.id = id;

    const prevText = saveBtn.textContent;
    saveBtn.disabled = true;
    saveBtn.textContent = 'Saving...';
    try {
      let saved;
      if (expertsState.editingId) {
        saved = await api(`/api/experts/${encodeURIComponent(expertsState.editingId)}`, 'PUT', payload);
        setExpertsStatus(`Saved expert "${saved.name}" (${saved.id}).`);
      } else {
        saved = await api('/api/experts', 'POST', payload);
        setExpertsStatus(`Created expert "${saved.name}" (${saved.id}).`);
      }
      closeExpertEditor();
      await loadExpertsView({preserveStatus: true});
    } catch (err) {
      setExpertsEditorError(err.message);
    } finally {
      saveBtn.disabled = false;
      saveBtn.textContent = prevText;
    }
  });

  $('#experts-import-file')?.addEventListener('change', async e => {
    setExpertsImportError('');
    clearExpertsImportPreview();
    const file = e.currentTarget.files?.[0];
    if (!file) return;
    expertsState.importFilename = file.name || '';
    try {
      const content = await file.text();
      const textEl = $('#experts-import-text');
      if (textEl) textEl.value = content;
    } catch (err) {
      setExpertsImportError(`Failed to read file: ${err.message}`);
    }
  });
  $('#experts-import-text')?.addEventListener('input', () => {
    setExpertsImportError('');
    clearExpertsImportPreview();
  });
  $('#experts-import-conflict')?.addEventListener('change', () => {
    setExpertsImportError('');
    clearExpertsImportPreview();
  });
  $('#experts-import-preview-btn')?.addEventListener('click', async () => {
    setExpertsImportError('');
    const btn = $('#experts-import-preview-btn');
    btn.disabled = true;
    try {
      const payload = buildExpertsImportPayload({dryRun: true});
      const result = await api('/api/experts/import', 'POST', payload);
      renderExpertsImportPreview(result);
    } catch (err) {
      clearExpertsImportPreview();
      setExpertsImportError(err.message);
    } finally {
      btn.disabled = false;
    }
  });
  $('#experts-import-commit-btn')?.addEventListener('click', async () => {
    setExpertsImportError('');
    const btn = $('#experts-import-commit-btn');
    btn.disabled = true;
    try {
      const payload = buildExpertsImportPayload({dryRun: false});
      const result = await api('/api/experts/import', 'POST', payload);
      const s = result.summary || {};
      $('#experts-import-dialog')?.close();
      setExpertsStatus(
        `Import complete: ${s.create || 0} created, ${s.overwrite || 0} overwritten, ${s.rename || 0} renamed, ${s.skip || 0} skipped${s.error ? `, ${s.error} errors` : ''}.`
      );
      await loadExpertsView({preserveStatus: true});
    } catch (err) {
      setExpertsImportError(err.message);
      btn.disabled = false;
    }
  });
}
bindExpertsView();

// --- Crons (scheduled jobs) + Tasks (job tracker) ---
// Both stores live in the Cockpit itself (not on the hc host), so these calls are never machine-routed by decorateApiRequest.
const crons = {items: [], volatile: false, key: '', editingId: null};
const tasks = {items: [], key: '', filter: 'all', search: '', expanded: new Set()};
const CRON_KIND_LABELS = {prompt: 'Prompt', command: 'Command'};
const TASK_STATUS_LABELS = {running: 'Running', pending: 'Pending', done: 'Done', failed: 'Failed', cancelled: 'Cancelled'};
const TASK_ORIGIN_LABELS = {ai: 'AiHead', cron: 'Cron', user: 'You', expert: 'Expert', manual: 'Manual'};

function relTime(ms) {
  const value = Number(ms);
  if (!value) return 'never';
  const diff = Date.now() - value;
  if (diff < 0) return 'soon';
  const s = Math.floor(diff / 1000);
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ago`;
  const d = Math.floor(h / 24);
  if (d < 30) return `${d}d ago`;
  return new Date(value).toLocaleDateString();
}
function absTime(ms) {
  const value = Number(ms);
  return value ? new Date(value).toLocaleString() : '';
}
function cronBadge(value, className) {
  const el = text('span', value, `chip ${className}`);
  return el;
}
async function refreshCrons() {
  const data = await api('/api/crons');
  crons.items = Array.isArray(data?.crons) ? data.crons : [];
  crons.volatile = Boolean(data?.volatile);
  const failed = crons.items.filter(c => c.enabled !== false && c.last_status === 'failed').length;
  countBadge('#crons-badge', failed);
  const volatileBadge = $('#crons-volatile');
  if (volatileBadge) volatileBadge.hidden = !crons.volatile;
  const key = JSON.stringify([crons.items, crons.volatile]);
  if (key === crons.key) return;
  crons.key = key;
  renderCrons();
}
function renderCrons() {
  const list = $('#crons-list');
  list.replaceChildren();
  if (!crons.items.length) {
    list.append(text('p', crons.volatile ? tr('crons.emptyVolatile', 'No crons. This Cockpit runs in non-persistent mode: crons are discarded when the app closes.') : tr('crons.empty', 'No crons yet. Create one with New Cron, or ask an AiHead session to schedule one.')));
    return;
  }
  const table = document.createElement('table');
  table.className = 'cron-table';
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  for (const [k, fallback] of [
    ['crons.col.enabled', 'Enabled'],
    ['crons.col.name', 'Name'],
    ['crons.col.schedule', 'Schedule'],
    ['crons.col.kind', 'Kind'],
    ['crons.col.host', 'Host'],
    ['crons.col.source', 'Source'],
    ['crons.col.lastRun', 'Last run'],
    ['crons.col.actions', 'Actions'],
  ]) {
    const th = document.createElement('th'); th.scope = 'col'; th.textContent = tr(k, fallback); headRow.append(th);
  }
  head.append(headRow);
  const body = document.createElement('tbody');
  for (const cron of crons.items) {
    const row = document.createElement('tr');
    row.className = 'cron-row';
    row.dataset.id = cron.id;

    const enabledCell = document.createElement('td');
    const toggle = document.createElement('input');
    toggle.type = 'checkbox';
    toggle.checked = cron.enabled !== false;
    toggle.setAttribute('role', 'switch');
    toggle.setAttribute('aria-label', `${toggle.checked ? 'Disable' : 'Enable'} cron ${cron.name}`);
    toggle.title = toggle.checked ? 'Enabled — uncheck to pause this cron' : 'Disabled — check to enable this cron';
    toggle.onchange = action(async () => {
      const enabled = toggle.checked;
      toggle.disabled = true;
      try {
        await api(`/api/crons/${encodeURIComponent(cron.id)}`, 'PATCH', {enabled});
        cron.enabled = enabled;
        crons.key = JSON.stringify([crons.items, crons.volatile]);
        notice(`${cron.name}: ${enabled ? 'enabled' : 'disabled'}.`);
      } catch (error) {
        toggle.checked = !enabled;
        throw error;
      } finally {
        toggle.disabled = false;
      }
    });
    enabledCell.append(toggle);

    const nameCell = document.createElement('td');
    const nameStrong = text('strong', cron.name || cron.id);
    nameStrong.title = cron.prompt || cron.line || '';
    nameCell.append(nameStrong);
    const detail = document.createElement('small');
    detail.className = 'cron-detail';
    const spec = [cron.harness, cron.model, cron.effort].filter(Boolean).join(' · ');
    detail.append(document.createTextNode([spec, cron.cwd, cron.timeout_s ? `timeout ${cron.timeout_s}s` : ''].filter(Boolean).join(' · ')));
    if (detail.textContent) nameCell.append(detail);

    const scheduleCell = document.createElement('td');
    scheduleCell.append(text('code', cron.schedule || '', 'cron-schedule'));
    const kindCell = document.createElement('td');
    kindCell.append(cronBadge(tr(`crons.kind.${cron.kind}`, CRON_KIND_LABELS[cron.kind] || nice(cron.kind)), `cron-kind kind-${cron.kind}`));
    const hostCell = document.createElement('td');
    hostCell.append(text('span', cron.on || 'local', 'cron-host'));
    const sourceCell = document.createElement('td');
    const source = cron.source === 'ai' ? tr('crons.source.ai', 'AI') : cron.source === 'user' ? tr('crons.source.user', 'User') : nice(cron.source);
    const sourceChip = cronBadge(source, `cron-source source-${cron.source || 'unknown'}`);
    if (cron.source === 'ai') sourceChip.title = tr('crons.createdByAi', 'Created by an AiHead session');
    sourceCell.append(sourceChip);

    const lastCell = document.createElement('td');
    const lastStatus = cron.last_status ? trStatus(cron.last_status, nice(cron.last_status)) : tr('crons.notRun', 'not run');
    const lastClass = ['running', 'done', 'failed', 'cancelled'].includes(cron.last_status) ? cron.last_status : 'idle';
    const last = text('span', lastStatus, `status ${lastClass}`);
    last.title = absTime(cron.last_run_ms);
    lastCell.append(last, text('span', cron.last_run_ms ? relTime(cron.last_run_ms) : '', 'cron-rel'));
    if (cron.run_count) lastCell.append(text('span', `${cron.run_count} run${cron.run_count === 1 ? '' : 's'}`, 'cron-rel'));

    const actionsCell = document.createElement('td');
    const actionRow = document.createElement('div');
    actionRow.className = 'cron-actions';
    const runBtn = text('button', tr('btn.runNow', 'Run now'));
    runBtn.type = 'button';
    runBtn.className = 'cron-action';
    runBtn.setAttribute('aria-label', `Run cron ${cron.name} now`);
    runBtn.onclick = action(async () => {
      runBtn.disabled = true;
      try {
        const result = await api(`/api/crons/${encodeURIComponent(cron.id)}/run`, 'POST', {});
        const session = String(result?.session_address || '');
        notice(session ? `${cron.name}: started in session ${session}.` : `${cron.name}: started.`);
        await Promise.allSettled([refreshTasks(), refreshCrons(), refreshFleet()]);
      } finally {
        runBtn.disabled = false;
      }
    });
    const editBtn = text('button', tr('btn.edit', 'Edit'));
    editBtn.type = 'button';
    editBtn.className = 'cron-action';
    editBtn.setAttribute('aria-label', `Edit cron ${cron.name}`);
    editBtn.onclick = action(() => openCronDialog(cron));
    const delBtn = text('button', '×');
    delBtn.type = 'button';
    delBtn.className = 'cron-delete';
    const delTitle = `Delete cron ${cron.name}`;
    delBtn.title = delTitle;
    delBtn.setAttribute('aria-label', delTitle);
    delBtn.onclick = action(async () => {
      if (!await confirmDeletion(`Delete cron "${cron.name}"? Its schedule is removed; running sessions are not killed.`)) return;
      await api(`/api/crons/${encodeURIComponent(cron.id)}`, 'DELETE');
      notice(`Cron "${cron.name}" deleted.`);
      await refreshCrons();
    });
    actionRow.append(runBtn, editBtn, delBtn);
    actionsCell.append(actionRow);

    row.append(enabledCell, nameCell, scheduleCell, kindCell, hostCell, sourceCell, lastCell, actionsCell);
    body.append(row);
  }
  table.append(head, body);
  list.append(table);
}
function openCronDialog(cron) {
  const dialog = $('#cron-dialog');
  const form = $('#cron-form');
  form.reset();
  crons.editingId = cron?.id || null;
  $('#cron-title').textContent = cron ? tr('crons.editTitle', 'Edit Cron') : tr('btn.newCron', 'New Cron');
  const hosts = $('#cron-host-options');
  hosts.replaceChildren();
  const seen = new Set();
  for (const name of (Array.isArray(state.machines) ? state.machines : []).map(machineEntryName).filter(Boolean)) {
    if (seen.has(name)) continue;
    seen.add(name);
    hosts.append(new Option(name, name));
  }
  if (cron) {
    for (const key of ['name', 'schedule', 'kind', 'on', 'cwd', 'harness', 'model', 'effort']) form.elements[key].value = cron[key] ?? '';
    form.elements.prompt.value = cron.kind === 'command' ? (cron.line ?? '') : (cron.prompt ?? '');
    form.elements.timeout_s.value = cron.timeout_s ?? '';
    form.elements.enabled.checked = cron.enabled !== false;
  }
  syncCronPromptLabel();
  if (!dialog.open) dialog.showModal();
  form.elements.name.focus();
}
function syncCronPromptLabel() {
  const form = $('#cron-form');
  const isCommand = form.elements.kind.value === 'command';
  const wrap = $('#cron-prompt-wrap');
  wrap.firstChild.textContent = isCommand ? tr('crons.field.commandLine', 'Command line') : tr('crons.field.prompt', 'Prompt');
  form.elements.prompt.placeholder = isCommand ? tr('crons.field.commandPlaceholder', 'Shell command to run on the host') : tr('crons.field.promptPlaceholder', 'Describe the job for the AiHead worker');
}
$('#cron-form').elements.kind.addEventListener('change', syncCronPromptLabel);
$('#cron-schedule-help')?.addEventListener('click', e => {
  const btn = e.target.closest('button[data-cron-example]');
  if (!btn) return;
  const input = $('#cron-form').elements.schedule;
  input.value = btn.dataset.cronExample;
  input.dispatchEvent(new Event('input', {bubbles: true}));
  input.focus();
});
$('#cron-new').onclick = () => openCronDialog(null);
$('#crons-refresh').onclick = action(refreshCrons);
$('#cron-form').onsubmit = action(async e => {
  e.preventDefault();
  const form = e.currentTarget;
  const data = fields(form);
  const kind = data.kind === 'command' ? 'command' : 'prompt';
  // Edits keep the cron's origin (an AI-created cron must not flip to user); creates default to user.
  const editing = crons.editingId ? crons.items.find(item => item.id === crons.editingId) : null;
  const source = editing?.source === 'ai' ? 'ai' : 'user';
  const payload = {name: data.name, schedule: data.schedule, kind, enabled: form.elements.enabled.checked, source};
  if (kind === 'command') payload.line = data.prompt; else payload.prompt = data.prompt;
  for (const key of ['on', 'cwd', 'harness', 'model', 'effort']) if (data[key]) payload[key] = data[key];
  if (data.timeout_s !== undefined && data.timeout_s !== '') payload.timeout_s = Number(data.timeout_s);
  if (crons.editingId) await api(`/api/crons/${encodeURIComponent(crons.editingId)}`, 'PATCH', payload);
  else await api('/api/crons', 'POST', payload);
  $('#cron-dialog').close();
  notice(`Cron "${payload.name}" ${crons.editingId ? 'saved' : 'created'}.`);
  await refreshCrons();
});

async function refreshTasks() {
  const data = await api('/api/tasks');
  tasks.items = Array.isArray(data?.tasks) ? data.tasks : [];
  countBadge('#tasks-badge', tasks.items.filter(t => t.status === 'running').length);
  const key = JSON.stringify(tasks.items);
  if (key === tasks.key) return;
  tasks.key = key;
  renderTasks();
}
function taskStatusBucket(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'running') return 'running';
  if (s === 'pending' || s === 'queued' || s === 'scheduled') return 'pending';
  if (s === 'done' || s === 'completed') return 'done';
  if (s === 'failed' || s === 'error') return 'failed';
  return s || 'unknown';
}
function formatTaskDuration(task) {
  const start = Number(task?.created_ms);
  if (!Number.isFinite(start) || start <= 0) return '—';
  const status = String(task?.status || '').toLowerCase();
  const rawEnd = status === 'running' ? Date.now() : Number(task?.updated_ms);
  const end = Number.isFinite(rawEnd) && rawEnd >= start ? rawEnd : start;
  const totalSec = Math.max(0, Math.floor((end - start) / 1000));
  if (totalSec < 60) return `${totalSec}s`;
  const totalMin = Math.floor(totalSec / 60);
  const sec = totalSec % 60;
  if (totalMin < 60) return `${totalMin}m ${sec}s`;
  const totalHr = Math.floor(totalMin / 60);
  const min = totalMin % 60;
  if (totalHr < 24) return `${totalHr}h ${min}m`;
  const days = Math.floor(totalHr / 24);
  const hr = totalHr % 24;
  return `${days}d ${hr}h`;
}
function copyTaskValue(value, btn) {
  const str = String(value || '');
  if (!str) return;
  const orig = btn?.textContent || 'Copy';
  const done = () => {
    if (!btn) return;
    btn.textContent = tr('btn.copied', 'Copied');
    setTimeout(() => { btn.textContent = orig; }, 1200);
  };
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(str).then(done).catch(() => {});
  } else {
    try {
      const ta = document.createElement('textarea');
      ta.value = str;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.append(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
      done();
    } catch {}
  }
}
function renderTaskFilters() {
  const container = $('#tasks-filters');
  if (!container) return;
  const counts = {all: tasks.items.length, running: 0, pending: 0, done: 0, failed: 0};
  for (const t of tasks.items) {
    const b = taskStatusBucket(t.status);
    if (b in counts) counts[b] += 1;
  }
  const defs = [
    ['all', tr('tasks.filter.all', 'All')],
    ['running', tr('status.running', 'Running')],
    ['pending', tr('status.pending', 'Pending')],
    ['done', tr('status.done', 'Done')],
    ['failed', tr('status.failed', 'Failed')],
  ];
  container.replaceChildren();
  for (const [id, label] of defs) {
    const btn = document.createElement('button');
    btn.type = 'button';
    const active = tasks.filter === id;
    btn.className = `task-filter-pill${active ? ' active' : ''}`;
    btn.dataset.filter = id;
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    btn.textContent = `${label} (${counts[id]})`;
    btn.onclick = () => {
      tasks.filter = id;
      renderTasks();
    };
    container.append(btn);
  }
}
function renderTasks() {
  renderTaskFilters();
  const list = $('#tasks-list');
  if (!list) return;
  list.replaceChildren();
  if (!tasks.items.length) {
    list.append(text('p', tr('tasks.empty', 'No tasks recorded yet.')));
    return;
  }
  const q = String(tasks.search || '').trim().toLowerCase();
  const filtered = tasks.items.filter(task => {
    if (tasks.filter !== 'all' && taskStatusBucket(task.status) !== tasks.filter) return false;
    if (!q) return true;
    const hay = [
      task.objective,
      task.info,
      task.verdict,
      task.id,
      task.origin,
      task.host,
      task.session_address,
    ].map(v => String(v || '').toLowerCase()).join(' ');
    return hay.includes(q);
  });
  if (!filtered.length) {
    list.append(text('p', tr('tasks.emptyFiltered', 'No tasks match the current filter.')));
    return;
  }
  const liveByAddr = new Map();
  for (const term of (state.terminals || [])) {
    const a = addr(term);
    if (a) liveByAddr.set(a, term);
  }
  const cards = document.createElement('div');
  cards.className = 'task-cards';
  for (const task of filtered) {
    const taskId = String(task.id || '');
    const safeId = taskId.replace(/[^a-zA-Z0-9_-]/g, '_');
    const detailId = `task-detail-${safeId}`;
    const isExpanded = tasks.expanded.has(taskId);
    const card = document.createElement('article');
    card.className = `task-card${isExpanded ? ' is-expanded' : ''}`;
    card.dataset.id = taskId;

    // Tier 1: primary row
    const main = document.createElement('div');
    main.className = 'task-card-main';

    const statusClass = ['running', 'done', 'failed', 'cancelled'].includes(task.status) ? task.status : 'idle';
    const statusPill = text('span', trStatus(task.status, TASK_STATUS_LABELS[task.status] || nice(task.status)), `status ${statusClass}`);
    main.append(statusPill);

    const body = document.createElement('div');
    body.className = 'task-card-body';
    const objective = text('div', task.objective || task.id, 'task-objective');
    objective.title = task.objective || '';
    body.append(objective);
    const meta = document.createElement('div');
    meta.className = 'task-card-meta';
    meta.append(cronBadge(tr(`tasks.origin.${task.origin}`, TASK_ORIGIN_LABELS[task.origin] || nice(task.origin)), `task-origin origin-${task.origin || 'unknown'}`));
    meta.append(text('span', task.host || 'local', 'cron-host'));
    if (taskId) {
      const shortId = text('span', taskId.slice(0, 8), 'task-short-id');
      shortId.title = taskId;
      meta.append(shortId);
    }
    body.append(meta);
    main.append(body);

    const dur = text('span', formatTaskDuration(task), 'task-duration');
    dur.title = `${absTime(task.created_ms)} → ${task.status === 'running' ? 'now' : absTime(task.updated_ms)}`;
    main.append(dur);

    const session = String(task.session_address || '');
    const liveTerm = session ? liveByAddr.get(session) : null;
    const sessionWrap = document.createElement('div');
    sessionWrap.className = 'task-card-session';
    if (session && liveTerm) {
      const open = text('button', tr('btn.openSession', 'Open session'));
      open.type = 'button';
      open.className = 'cron-action';
      open.title = session;
      open.setAttribute('aria-label', `Open session for task ${task.objective || task.id}`);
      open.onclick = action(() => openTerminal(session));
      sessionWrap.append(open);
    } else {
      sessionWrap.append(text('span', session ? tr('tasks.sessionClosed', 'closed') : '—', 'cron-rel'));
    }
    main.append(sessionWrap);

    const actions = document.createElement('div');
    actions.className = 'task-card-actions';
    const detail = document.createElement('div');
    detail.id = detailId;
    detail.className = 'task-card-detail';
    detail.hidden = !isExpanded;

    const expandBtn = text('button', isExpanded ? tr('tasks.hideDetails', 'Hide') : tr('tasks.showDetails', 'Details'));
    expandBtn.type = 'button';
    expandBtn.className = 'cron-action task-expand-btn';
    expandBtn.setAttribute('aria-expanded', isExpanded ? 'true' : 'false');
    expandBtn.setAttribute('aria-controls', detailId);
    expandBtn.setAttribute('aria-label', `Toggle details for task ${task.objective || task.id}`);
    expandBtn.onclick = () => {
      const nowOpen = !tasks.expanded.has(taskId);
      if (nowOpen) tasks.expanded.add(taskId); else tasks.expanded.delete(taskId);
      detail.hidden = !nowOpen;
      card.classList.toggle('is-expanded', nowOpen);
      expandBtn.setAttribute('aria-expanded', nowOpen ? 'true' : 'false');
      expandBtn.textContent = nowOpen ? tr('tasks.hideDetails', 'Hide') : tr('tasks.showDetails', 'Details');
    };
    actions.append(expandBtn);

    const del = text('button', tr('btn.delete', 'Delete'));
    del.type = 'button';
    del.className = 'cron-action danger';
    del.setAttribute('aria-label', `Delete task ${task.objective || task.id}`);
    del.onclick = action(async () => {
      const status = String(task.status || '').toLowerCase();
      const needsConfirm = ['running', 'pending', 'queued', 'scheduled'].includes(status);
      if (needsConfirm && !confirm(`${tr('tasks.deleteConfirm', 'Delete task')} "${task.objective || task.id}"?`)) return;
      await api(`/api/tasks/${encodeURIComponent(task.id)}`, 'DELETE');
      tasks.expanded.delete(taskId);
      await refreshTasks();
    });
    actions.append(del);
    main.append(actions);

    // Tier 2: expandable detail panel
    const detailGrid = document.createElement('div');
    detailGrid.className = 'task-detail-grid';
    const addField = (label, value, extraClass = '') => {
      const row = document.createElement('div');
      row.className = `task-detail-field${extraClass ? ` ${extraClass}` : ''}`;
      row.append(text('span', label, 'task-detail-label'));
      row.append(text('div', value, 'task-detail-value'));
      detailGrid.append(row);
    };
    const addCopyField = (label, value) => {
      const row = document.createElement('div');
      row.className = 'task-detail-field';
      row.append(text('span', label, 'task-detail-label'));
      const valWrap = document.createElement('div');
      valWrap.className = 'task-copy-row';
      valWrap.append(text('code', value || '—', 'task-detail-code'));
      if (value) {
        const copyBtn = text('button', tr('btn.copy', 'Copy'));
        copyBtn.type = 'button';
        copyBtn.className = 'cron-action task-copy-btn';
        copyBtn.setAttribute('aria-label', `Copy ${label}`);
        copyBtn.onclick = () => copyTaskValue(value, copyBtn);
        valWrap.append(copyBtn);
      }
      row.append(valWrap);
      detailGrid.append(row);
    };

    addField(tr('tasks.col.objective', 'Objective'), task.objective || task.id, 'task-detail-full');
    if (task.info) addField(tr('tasks.field.info', 'Info / details'), String(task.info), 'task-detail-full');
    if (task.verdict) addField(tr('tasks.verdict', 'Verdict'), String(task.verdict), 'task-detail-full');
    addField(tr('tasks.col.created', 'Created'), absTime(task.created_ms));
    addField(tr('tasks.col.updated', 'Updated'), absTime(task.updated_ms));
    addCopyField(tr('tasks.field.id', 'Task ID'), taskId);
    addCopyField(tr('tasks.col.session', 'Session address'), session);

    if (liveTerm) {
      const harness = liveTerm.harness || liveTerm.agent || '';
      const model = liveTerm.model || '';
      const hm = [harness, model].filter(Boolean).join(' / ') || '—';
      const termCwd = liveTerm.cwd || liveTerm.repo || '';
      const cwd = termCwd || '—';
      const tState = liveTerm.status || liveTerm.state || 'running';
      addField(tr('tasks.live.harness', 'Harness / Model'), hm);
      addField(tr('tasks.live.cwd', 'CWD / Repo'), cwd);
      addField(tr('tasks.live.state', 'Terminal state'), String(tState));

      if (termCwd) {
        const gitRow = document.createElement('div');
        gitRow.className = 'task-detail-field task-detail-full task-git-section';
        const gitControls = document.createElement('div');
        gitControls.className = 'task-git-controls';
        const gitStatus = text('span', '', 'task-git-status');
        const gitOutput = document.createElement('pre');
        gitOutput.className = 'task-git-diff';
        gitOutput.hidden = true;

        const diffBtn = text('button', tr('tasks.git.diff', 'Diff'));
        diffBtn.type = 'button';
        diffBtn.className = 'cron-action';
        diffBtn.onclick = action(async () => {
          diffBtn.disabled = true;
          gitStatus.textContent = tr('tasks.git.loading', 'Loading diff…');
          try {
            const res = await api(`/api/git/diff?cwd=${encodeURIComponent(termCwd)}`);
            const files = Array.isArray(res.files) ? res.files : [];
            const header = files.length
              ? files.map((f) => `${f.status}\t${f.path}`).join('\n')
              : tr('tasks.git.clean', 'No uncommitted changes.');
            const body = res.diff ? `\n\n${res.diff}` : '';
            const trunc = res.truncated ? '\n\n[diff truncated at 50KB]' : '';
            gitOutput.textContent = `${header}${body}${trunc}`;
            gitOutput.hidden = false;
            gitStatus.textContent = files.length
              ? `${files.length} file${files.length === 1 ? '' : 's'} changed${res.truncated ? ' (truncated)' : ''}`
              : tr('tasks.git.clean', 'No uncommitted changes.');
          } catch (err) {
            gitStatus.textContent = '';
            throw err;
          } finally {
            diffBtn.disabled = false;
          }
        });

        const cpBtn = text('button', tr('tasks.git.checkpoint', 'Checkpoint'));
        cpBtn.type = 'button';
        cpBtn.className = 'cron-action';
        cpBtn.onclick = action(async () => {
          cpBtn.disabled = true;
          gitStatus.textContent = tr('tasks.git.saving', 'Creating checkpoint…');
          try {
            const res = await api('/api/git/checkpoints', 'POST', {
              cwd: termCwd,
              label: String(task.id || '').slice(0, 16),
            });
            const cp = res.checkpoint || {};
            gitStatus.textContent = cp.ref
              ? `Saved ${cp.ref}`
              : tr('tasks.git.saved', 'Checkpoint saved');
          } catch (err) {
            gitStatus.textContent = '';
            throw err;
          } finally {
            cpBtn.disabled = false;
          }
        });

        gitControls.append(diffBtn, cpBtn, gitStatus);
        gitRow.append(gitControls, gitOutput);
        detailGrid.append(gitRow);
      }
    }

    detail.append(detailGrid);
    card.append(main, detail);
    cards.append(card);
  }
  list.append(cards);
}
$('#tasks-search')?.addEventListener('input', (ev) => {
  tasks.search = String(ev.target?.value || '');
  renderTasks();
});
$('#tasks-refresh').onclick = action(refreshTasks);
$('#task-add')?.addEventListener('click', () => {
  const form = $('#task-add-form');
  if (!form) return;
  form.hidden = !form.hidden;
  if (!form.hidden) $('#task-objective-input')?.focus();
});
$('#task-add-cancel')?.addEventListener('click', () => {
  const form = $('#task-add-form');
  if (!form) return;
  form.reset();
  form.hidden = true;
});
$('#task-add-form')?.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const form = ev.currentTarget;
  const objective = String($('#task-objective-input')?.value || '').trim();
  if (!objective) { notice(tr('tasks.objectiveRequired', 'Objective is required.')); return; }
  const info = String($('#task-info-input')?.value || '').trim();
  const origin = $('#task-origin-input')?.value || 'manual';
  const status = $('#task-status-input')?.value || 'pending';
  try {
    const payload = {objective, origin, status};
    if (info) payload.info = info;
    await api('/api/tasks', 'POST', payload);
    form.reset();
    form.hidden = true;
    await refreshTasks();
  } catch (e) {
    notice(e.message || 'Could not add task.');
  }
});

// Keep Prompt, Decisions, and Launch settings independent.
let personaLoaded = false;
let personaPromptSaved = '';
let personaDecisionsSaved = '';
let personaLaunchSaved = null;
let personaLaunchOptions = null;
let personaLaunchDraft = {mode: 'subagent', model_source: 'inherit', harness: '', model: '', effort: ''};

function defaultPersonaLaunchDraft() {
  return {mode: 'subagent', model_source: 'inherit', harness: '', model: '', effort: ''};
}
function normalizePersonaLaunchSpec(spec) {
  if (!spec || typeof spec !== 'object') return defaultPersonaLaunchDraft();
  return {
    mode: spec.mode === 'oneshot' ? 'oneshot' : 'subagent',
    model_source: spec.model_source === 'explicit' ? 'explicit' : 'inherit',
    harness: spec.harness || '',
    model: spec.model || '',
    effort: spec.effort || '',
  };
}
function personaLaunchPayloadFromDraft(draft) {
  if (draft.model_source === 'inherit') {
    return {mode: 'subagent', model_source: 'inherit', harness: null, model: null, effort: null};
  }
  return {
    mode: draft.mode,
    model_source: 'explicit',
    harness: draft.harness || null,
    model: (draft.model || '').trim() || null,
    effort: draft.effort || null,
  };
}
function personaLaunchSummaryText(spec, errorObj) {
  if (errorObj) return 'Saved route: invalid (save or restore launch defaults to repair)';
  if (!spec || spec.model_source !== 'explicit') {
    return 'Saved route: subagent · inherit parent harness, model, and effort';
  }
  const modeLbl = spec.mode === 'oneshot' ? 'one-shot CLI' : 'subagent';
  const effortTxt = spec.effort ? ` · effort ${spec.effort}` : ' · harness default effort';
  return `Saved route: ${modeLbl} · ${spec.harness || '?'} / ${spec.model || '?'}${effortTxt}`;
}
function personaLaunchHarnessList(mode) {
  return personaLaunchOptions?.[mode]?.harnesses || [];
}
function personaLaunchHarnessOption(mode, harnessId) {
  return personaLaunchHarnessList(mode).find(h => h.id === harnessId) || null;
}
function isPersonaModelEffortEncoded(harnessId, modelId, mode) {
  if (mode !== 'oneshot' || harnessId !== 'agy') return false;
  const cfg = personaLaunchOptions?.oneshot;
  const suffixes = cfg?.encoded_effort_suffixes || ['-low', '-medium', '-high', '-max', '-xhigh'];
  const slug = String(modelId || '').trim().toLowerCase();
  const flashBase = String(cfg?.flash_base || 'gemini-3.8-flash').toLowerCase();
  if (!slug || slug === flashBase) return false;
  return suffixes.some(s => slug.endsWith(s));
}
function clearPersonaLaunchFieldErrors() {
  for (const field of ['mode', 'model_source', 'harness', 'model', 'effort']) {
    const errEl = $(`#persona-launch-err-${field}`);
    if (errEl) { errEl.textContent = ''; errEl.hidden = true; }
  }
  for (const sel of [
    '#persona-launch-mode',
    '#persona-launch-model-source',
    '#persona-launch-harness',
    '#persona-launch-model-select',
    '#persona-launch-model-input',
    '#persona-launch-effort',
  ]) {
    const el = $(sel);
    if (!el) continue;
    el.setAttribute?.('aria-invalid', 'false');
    const hintId = el.dataset?.hintId;
    if (hintId) el.setAttribute?.('aria-describedby', hintId);
  }
}
function showPersonaLaunchFieldError(field, message) {
  clearPersonaLaunchFieldErrors();
  const raw = String(field || '');
  const key = raw.startsWith('launch_spec.') ? raw.slice('launch_spec.'.length) : raw;
  const errEl = $(`#persona-launch-err-${key}`);
  if (errEl) {
    errEl.textContent = message;
    errEl.hidden = false;
  }
  const controlMap = {
    mode: $('#persona-launch-mode'),
    model_source: $('#persona-launch-model-source'),
    harness: $('#persona-launch-harness'),
    effort: $('#persona-launch-effort'),
    model: ($('#persona-launch-model-select') && !$('#persona-launch-model-select').hidden)
      ? $('#persona-launch-model-select')
      : $('#persona-launch-model-input'),
  };
  const target = controlMap[key];
  if (target) {
    target.setAttribute?.('aria-invalid', 'true');
    const ids = [];
    const hintId = target.dataset?.hintId;
    if (hintId) ids.push(hintId);
    if (errEl?.id) ids.push(errEl.id);
    if (ids.length) target.setAttribute?.('aria-describedby', ids.join(' '));
    target.focus?.();
  }
  const statusEl = $('#persona-launch-status');
  if (statusEl) statusEl.textContent = message;
}
function setPersonaDirtyChip(chipEl, discardBtn, dirty) {
  if (chipEl) {
    chipEl.textContent = dirty ? 'Unsaved changes' : 'Saved';
    chipEl.className = `chip ${dirty ? 'working' : 'good'}`;
  }
  if (discardBtn) discardBtn.disabled = !dirty;
}
function isPersonaPromptDirty() {
  return personaLoaded && ($('#persona-prompt')?.value ?? '') !== personaPromptSaved;
}
function isPersonaDecisionsDirty() {
  return personaLoaded && ($('#persona-decisions')?.value ?? '') !== personaDecisionsSaved;
}
function isPersonaLaunchDirty() {
  if (!personaLoaded) return false;
  const saved = normalizePersonaLaunchSpec(personaLaunchSaved);
  return JSON.stringify(personaLaunchDraft) !== JSON.stringify(saved);
}
function updatePersonaDirtyState() {
  setPersonaDirtyChip($('#persona-prompt-dirty'), $('#persona-discard-prompt'), isPersonaPromptDirty());
  setPersonaDirtyChip($('#persona-decisions-dirty'), $('#persona-discard-decisions'), isPersonaDecisionsDirty());
  setPersonaDirtyChip($('#persona-launch-dirty'), $('#persona-discard-launch'), isPersonaLaunchDirty());
}
function syncPersonaEffortControls(effortEl, activeHarness, encoded, isInherit) {
  const supportedEfforts = encoded ? [] : (activeHarness?.supported_efforts || []);
  if (encoded || !supportedEfforts.includes(personaLaunchDraft.effort)) {
    personaLaunchDraft.effort = '';
  }
  if (effortEl) {
    const nextValues = ['', ...supportedEfforts];
    const curValues = (effortEl.options || []).map(o => o.value);
    const optionsChanged = nextValues.length !== curValues.length
      || nextValues.some((v, i) => v !== curValues[i]);
    if (optionsChanged && typeof effortEl.replaceChildren === 'function') {
      effortEl.replaceChildren(new Option('Harness default', ''));
      for (const eff of supportedEfforts) {
        effortEl.add(new Option(eff, eff));
      }
    }
    effortEl.value = personaLaunchDraft.effort || '';
    effortEl.disabled = isInherit || !activeHarness || !activeHarness.supported || !activeHarness.enabled || supportedEfforts.length === 0;
  }
  const effortHint = $('#persona-launch-effort-hint');
  if (effortHint) {
    if (encoded) effortHint.textContent = 'Effort is already encoded in this model variant.';
    else if (activeHarness?.effort_hint) effortHint.textContent = activeHarness.effort_hint;
    else if (activeHarness && !supportedEfforts.length) effortHint.textContent = 'Explicit effort is unsupported for this route.';
    else effortHint.textContent = 'Leaving this on Harness default sends no explicit effort override.';
  }
}
function renderPersonaLaunchControls() {
  const modeEl = $('#persona-launch-mode');
  const sourceEl = $('#persona-launch-model-source');
  const explicitGroup = $('#persona-launch-explicit-fields');
  const harnessEl = $('#persona-launch-harness');
  const modelLabel = $('#persona-launch-model-label');
  const modelSelect = $('#persona-launch-model-select');
  const modelInput = $('#persona-launch-model-input');
  const effortEl = $('#persona-launch-effort');
  const modeHint = $('#persona-launch-mode-hint');
  const sourceHint = $('#persona-launch-source-hint');
  const harnessHint = $('#persona-launch-harness-hint');
  const modelHint = $('#persona-launch-model-hint');

  if (!modeEl || !sourceEl || !explicitGroup || !harnessEl || !effortEl) return;

  if (personaLaunchDraft.mode === 'oneshot') {
    personaLaunchDraft.model_source = 'explicit';
  }
  modeEl.value = personaLaunchDraft.mode;
  sourceEl.value = personaLaunchDraft.model_source;
  const inheritOpt = [...(sourceEl.options || [])].find(o => o.value === 'inherit');
  if (inheritOpt) inheritOpt.disabled = personaLaunchDraft.mode === 'oneshot';

  if (modeHint) {
    if (personaLaunchDraft.mode === 'oneshot') {
      modeHint.textContent = 'One-shot CLI launches require explicit settings because there is no parent harness session to inherit from.';
    } else if (personaLaunchDraft.model_source === 'explicit') {
      modeHint.textContent = 'Harness must match the calling agent.';
    } else {
      modeHint.textContent = 'Runs inside the calling harness session using its active route.';
    }
  }
  if (sourceHint) {
    sourceHint.textContent = personaLaunchDraft.model_source === 'inherit'
      ? 'Harness, model, and reasoning effort are inherited from the parent session.'
      : (personaLaunchDraft.mode === 'subagent'
        ? 'Explicit subagent settings: harness must match the calling agent.'
        : 'Choose the standalone CLI harness, exact model, and optional effort.');
  }

  const isInherit = personaLaunchDraft.model_source === 'inherit';
  if (isInherit) {
    personaLaunchDraft.harness = '';
    personaLaunchDraft.model = '';
    personaLaunchDraft.effort = '';
  }
  explicitGroup.hidden = isInherit;
  explicitGroup.disabled = isInherit;

  const harnesses = personaLaunchHarnessList(personaLaunchDraft.mode);
  if (typeof harnessEl.replaceChildren === 'function') {
    harnessEl.replaceChildren(new Option('Select a harness…', ''));
    for (const h of harnesses) {
      const suffix = !h.supported
        ? ` (unavailable: ${h.blocked_reason || 'unsupported'})`
        : (!h.enabled ? ' (disabled by policy)' : '');
      const opt = new Option(`${h.label || h.id}${suffix}`, h.id);
      opt.disabled = !h.supported || !h.enabled;
      harnessEl.add(opt);
    }
  }
  const activeHarness = personaLaunchHarnessOption(personaLaunchDraft.mode, personaLaunchDraft.harness);
  harnessEl.value = activeHarness ? activeHarness.id : '';
  harnessEl.disabled = isInherit;
  if (harnessHint) {
    if (activeHarness?.blocked_reason) harnessHint.textContent = activeHarness.blocked_reason;
    else if (personaLaunchDraft.mode === 'subagent' && !isInherit) harnessHint.textContent = 'Harness must match the calling agent.';
    else harnessHint.textContent = '';
  }

  const allowlist = Array.isArray(activeHarness?.allowed_models) ? activeHarness.allowed_models : null;
  const useSelect = allowlist !== null;
  if (modelSelect && modelInput) {
    modelSelect.hidden = !useSelect;
    modelSelect.disabled = isInherit || !useSelect || allowlist.length === 0;
    modelInput.hidden = useSelect;
    modelInput.disabled = isInherit || useSelect || !activeHarness || !activeHarness.supported || !activeHarness.enabled;
    if (modelLabel) modelLabel.setAttribute?.('for', useSelect ? 'persona-launch-model-select' : 'persona-launch-model-input');
    if (useSelect && typeof modelSelect.replaceChildren === 'function') {
      modelSelect.replaceChildren(new Option(allowlist.length ? 'Select a model…' : 'No models allowed by policy', ''));
      for (const modelId of allowlist) {
        modelSelect.add(new Option(modelId, modelId));
      }
      modelSelect.value = allowlist.includes(personaLaunchDraft.model) ? personaLaunchDraft.model : '';
    } else {
      modelInput.value = personaLaunchDraft.model || '';
    }
  }
  if (modelHint) {
    if (allowlist !== null && allowlist.length === 0) {
      modelHint.textContent = 'Project policy allows no models for this harness ([]).';
    } else if (activeHarness?.model_hint) {
      modelHint.textContent = activeHarness.model_hint;
    } else if (allowlist !== null) {
      modelHint.textContent = 'Filtered to project allowlist. No model is pre-selected by default.';
    } else {
      modelHint.textContent = 'Enter the exact model ID. No model is pre-selected by default.';
    }
  }

  const encoded = isPersonaModelEffortEncoded(personaLaunchDraft.harness, personaLaunchDraft.model, personaLaunchDraft.mode);
  syncPersonaEffortControls(effortEl, activeHarness, encoded, isInherit);

  updatePersonaDirtyState();
}
function renderPersona(data, parts = {prompt: true, decisions: true, launch: true}) {
  if (data.launch_options) personaLaunchOptions = data.launch_options;
  const kindEl = $('#persona-kind');
  if (kindEl) kindEl.textContent = data.is_custom ? 'Custom Override' : 'Repo Default';
  const promptPathEl = $('#persona-prompt-path');
  if (promptPathEl) promptPathEl.textContent = data.prompt_path || '';
  const decisionsPathEl = $('#persona-decisions-path');
  if (decisionsPathEl) decisionsPathEl.textContent = data.decisions_path || '';
  if (parts.prompt) {
    personaPromptSaved = data.prompt || '';
    if ($('#persona-prompt')) $('#persona-prompt').value = personaPromptSaved;
  }
  if (parts.decisions) {
    personaDecisionsSaved = data.decisions || '';
    if ($('#persona-decisions')) $('#persona-decisions').value = personaDecisionsSaved;
  }
  if (parts.launch) {
    personaLaunchSaved = data.launch_spec ?? null;
    personaLaunchDraft = normalizePersonaLaunchSpec(personaLaunchSaved);
    const errBanner = $('#persona-launch-error');
    if (errBanner) {
      const errMsg = data.launch_error?.error || '';
      errBanner.textContent = errMsg;
      errBanner.hidden = !errMsg;
    }
    const summaryEl = $('#persona-launch-summary');
    if (summaryEl) summaryEl.textContent = personaLaunchSummaryText(personaLaunchSaved, data.launch_error);
    clearPersonaLaunchFieldErrors();
    renderPersonaLaunchControls();
  }
  personaLoaded = true;
  updatePersonaDirtyState();
}
function bindPersonaEditors() {
  const modeEl = $('#persona-launch-mode');
  const sourceEl = $('#persona-launch-model-source');
  const harnessEl = $('#persona-launch-harness');
  const modelSelect = $('#persona-launch-model-select');
  const modelInput = $('#persona-launch-model-input');
  const effortEl = $('#persona-launch-effort');

  for (const [el, hintId] of [
    [modeEl, 'persona-launch-mode-hint'],
    [sourceEl, 'persona-launch-source-hint'],
    [harnessEl, 'persona-launch-harness-hint'],
    [modelSelect, 'persona-launch-model-hint'],
    [modelInput, 'persona-launch-model-hint'],
    [effortEl, 'persona-launch-effort-hint'],
  ]) {
    if (el) el.dataset.hintId = hintId;
  }

  $('#persona-prompt')?.addEventListener('input', () => {
    updatePersonaDirtyState();
  });
  $('#persona-decisions')?.addEventListener('input', () => {
    updatePersonaDirtyState();
  });
  modeEl?.addEventListener('change', () => {
    const nextMode = modeEl.value === 'oneshot' ? 'oneshot' : 'subagent';
    personaLaunchDraft.mode = nextMode;
    if (nextMode === 'oneshot') {
      personaLaunchDraft.model_source = 'explicit';
    }
    const nextHarness = personaLaunchHarnessOption(nextMode, personaLaunchDraft.harness);
    if (!nextHarness || !nextHarness.supported || !nextHarness.enabled) {
      personaLaunchDraft.harness = '';
      personaLaunchDraft.model = '';
      personaLaunchDraft.effort = '';
    } else {
      const nextAllow = Array.isArray(nextHarness.allowed_models) ? nextHarness.allowed_models : null;
      if (nextAllow !== null && !nextAllow.includes(personaLaunchDraft.model)) {
        personaLaunchDraft.model = '';
      } else if (personaLaunchDraft.harness === 'agy') {
        personaLaunchDraft.model = '';
      }
      if (!(nextHarness.supported_efforts || []).includes(personaLaunchDraft.effort)) {
        personaLaunchDraft.effort = '';
      }
    }
    clearPersonaLaunchFieldErrors();
    renderPersonaLaunchControls();
  });
  sourceEl?.addEventListener('change', () => {
    const nextSource = sourceEl.value === 'explicit' ? 'explicit' : 'inherit';
    personaLaunchDraft.model_source = personaLaunchDraft.mode === 'oneshot' ? 'explicit' : nextSource;
    if (personaLaunchDraft.model_source === 'inherit') {
      personaLaunchDraft.harness = '';
      personaLaunchDraft.model = '';
      personaLaunchDraft.effort = '';
    }
    clearPersonaLaunchFieldErrors();
    renderPersonaLaunchControls();
  });
  harnessEl?.addEventListener('change', () => {
    const nextId = harnessEl.value || '';
    if (nextId !== personaLaunchDraft.harness) {
      personaLaunchDraft.harness = nextId;
      personaLaunchDraft.model = '';
      personaLaunchDraft.effort = '';
    }
    clearPersonaLaunchFieldErrors();
    renderPersonaLaunchControls();
  });
  modelSelect?.addEventListener('change', () => {
    personaLaunchDraft.model = modelSelect.value || '';
    if (isPersonaModelEffortEncoded(personaLaunchDraft.harness, personaLaunchDraft.model, personaLaunchDraft.mode)) {
      personaLaunchDraft.effort = '';
    }
    clearPersonaLaunchFieldErrors();
    renderPersonaLaunchControls();
  });
  modelInput?.addEventListener('input', () => {
    personaLaunchDraft.model = modelInput.value;
    const isInherit = personaLaunchDraft.model_source === 'inherit';
    const activeHarness = personaLaunchHarnessOption(personaLaunchDraft.mode, personaLaunchDraft.harness);
    const encoded = isPersonaModelEffortEncoded(personaLaunchDraft.harness, personaLaunchDraft.model, personaLaunchDraft.mode);
    syncPersonaEffortControls(effortEl, activeHarness, encoded, isInherit);
    clearPersonaLaunchFieldErrors();
    updatePersonaDirtyState();
  });
  effortEl?.addEventListener('change', () => {
    personaLaunchDraft.effort = effortEl.value || '';
    clearPersonaLaunchFieldErrors();
    updatePersonaDirtyState();
  });
}
async function loadPersona() {
  renderPersona(await api('/api/persona'), {prompt: true, decisions: true, launch: true});
  if ($('#persona-status')) $('#persona-status').textContent = 'Persona loaded.';
  if ($('#persona-prompt-status')) $('#persona-prompt-status').textContent = '';
  if ($('#persona-decisions-status')) $('#persona-decisions-status').textContent = '';
  if ($('#persona-launch-status')) $('#persona-launch-status').textContent = '';
}
bindPersonaEditors();
$('#persona-reload').onclick = action(async () => {
  const anyDirty = isPersonaPromptDirty() || isPersonaDecisionsDirty() || isPersonaLaunchDirty();
  if (personaLoaded && anyDirty && !confirm('Reload all persona sections from disk and discard unsaved edits?')) return;
  await loadPersona();
});
$('#persona-discard-prompt').onclick = () => {
  if ($('#persona-prompt')) $('#persona-prompt').value = personaPromptSaved;
  if ($('#persona-prompt-status')) $('#persona-prompt-status').textContent = 'Prompt edits discarded.';
  updatePersonaDirtyState();
};
$('#persona-discard-decisions').onclick = () => {
  if ($('#persona-decisions')) $('#persona-decisions').value = personaDecisionsSaved;
  if ($('#persona-decisions-status')) $('#persona-decisions-status').textContent = 'Decision log edits discarded.';
  updatePersonaDirtyState();
};
$('#persona-discard-launch').onclick = () => {
  personaLaunchDraft = normalizePersonaLaunchSpec(personaLaunchSaved);
  clearPersonaLaunchFieldErrors();
  renderPersonaLaunchControls();
  if ($('#persona-launch-status')) $('#persona-launch-status').textContent = 'Launch settings edits discarded.';
};
$('#persona-save-prompt').onclick = action(async () => {
  try {
    renderPersona(
      await api('/api/persona', 'PUT', {prompt: $('#persona-prompt').value}),
      {prompt: true, decisions: false, launch: false},
    );
    if ($('#persona-prompt-status')) $('#persona-prompt-status').textContent = 'Prompt saved.';
    if ($('#persona-status')) $('#persona-status').textContent = 'Prompt saved.';
  } catch (err) {
    if ($('#persona-prompt-status')) $('#persona-prompt-status').textContent = err.message;
  }
});
$('#persona-save-decisions').onclick = action(async () => {
  try {
    renderPersona(
      await api('/api/persona', 'PUT', {decisions: $('#persona-decisions').value}),
      {prompt: false, decisions: true, launch: false},
    );
    if ($('#persona-decisions-status')) $('#persona-decisions-status').textContent = 'Decisions saved.';
    if ($('#persona-status')) $('#persona-status').textContent = 'Decisions saved.';
  } catch (err) {
    if ($('#persona-decisions-status')) $('#persona-decisions-status').textContent = err.message;
  }
});
$('#persona-launch-form').onsubmit = async e => {
  e.preventDefault();
  clearPersonaLaunchFieldErrors();
  const payload = personaLaunchPayloadFromDraft(personaLaunchDraft);
  if ($('#persona-launch-status')) $('#persona-launch-status').textContent = 'Saving launch settings...';
  try {
    const saved = await api('/api/persona', 'PUT', {launch_spec: payload});
    renderPersona(saved, {prompt: false, decisions: false, launch: true});
    if ($('#persona-launch-status')) $('#persona-launch-status').textContent = 'Launch settings saved.';
    if ($('#persona-status')) $('#persona-status').textContent = 'Launch settings saved.';
  } catch (err) {
    if (err.field) showPersonaLaunchFieldError(err.field, err.message);
    else if ($('#persona-launch-status')) $('#persona-launch-status').textContent = err.message;
  }
};
$('#persona-reset').onclick = () => {
  const dialog = $('#persona-reset-dialog');
  dialog.returnValue = '';
  dialog.showModal();
};
$('#persona-reset-dialog').addEventListener('close', action(async () => {
  if ($('#persona-reset-dialog').returnValue !== 'reset') return;
  renderPersona(await api('/api/persona/reset', 'POST', {}), {prompt: true, decisions: false, launch: false});
  if ($('#persona-prompt-status')) $('#persona-prompt-status').textContent = 'Prompt reset to default.';
  if ($('#persona-status')) $('#persona-status').textContent = 'Prompt reset to default.';
}));
$('#persona-restore-launch').onclick = () => {
  const dialog = $('#persona-launch-reset-dialog');
  dialog.returnValue = '';
  dialog.showModal();
};
$('#persona-launch-reset-dialog').addEventListener('close', action(async () => {
  if ($('#persona-launch-reset-dialog').returnValue !== 'restore') return;
  const saved = await api('/api/persona', 'PUT', {launch_spec: null});
  renderPersona(saved, {prompt: false, decisions: false, launch: true});
  if ($('#persona-launch-status')) $('#persona-launch-status').textContent = 'Launch defaults restored.';
  if ($('#persona-status')) $('#persona-status').textContent = 'Launch defaults restored.';
}));
$('#persona-add-form').onsubmit = action(async e => {
  e.preventDefault();
  if (isPersonaDecisionsDirty()) {
    if ($('#persona-decisions-status')) $('#persona-decisions-status').textContent = 'Save or discard your raw decisions edits before adding a decision.';
    return;
  }
  const form = e.currentTarget;
  renderPersona(
    await api('/api/persona/decisions', 'POST', fields(form)),
    {prompt: false, decisions: true, launch: false},
  );
  form.reset();
  if ($('#persona-decisions-status')) $('#persona-decisions-status').textContent = 'Decision added.';
  if ($('#persona-status')) $('#persona-status').textContent = 'Decision added.';
});

(() => {
  const tauri = typeof window !== 'undefined' ? (window.__TAURI__?.core?.invoke ? window.__TAURI__.core.invoke : window.__TAURI_INTERNALS__?.invoke?.bind(window.__TAURI_INTERNALS__)) : null;
  if (!tauri) return;
  const banner = $('#hc-banner'), text = $('#hc-banner-text'), btn = $('#hc-install');
  const check = async () => {
    try { const found = await tauri('check_local_hc'); banner.hidden = !!found; if (found) text.textContent = ''; return !!found; }
    catch (e) { return true; }
  };
  $('#hc-dismiss').addEventListener('click', () => { banner.hidden = true; });
  btn.addEventListener('click', async () => {
    btn.disabled = true; text.textContent = 'Installing hc… this may take a minute.';
    try {
      const r = await tauri('install_local_hc');
      const found = await check();
      if (!found) { banner.hidden = false; text.textContent = (r.ok ? 'Installer finished but hc was not found (restart may be required). ' : `Install failed (exit ${r.exit_code ?? '?'}). `) + String(r.stderr || r.stdout || '').slice(0, 300); }
    } catch (e) { banner.hidden = false; text.textContent = `Install failed: ${e}`; }
    btn.disabled = false;
  });
  check();
})();

function showVaultStatus(message) {
  const el = $('#vault-status');
  const err = $('#vault-error');
  if (err) { err.hidden = true; err.textContent = ''; }
  if (!el) return;
  el.textContent = message || '';
  el.hidden = !message;
}
function showVaultError(message) {
  const el = $('#vault-error');
  const status = $('#vault-status');
  if (status) { status.hidden = true; status.textContent = ''; }
  if (!el) return;
  el.textContent = message || 'Vault request failed.';
  el.hidden = false;
}
function setVaultFieldError(fieldId, errorId, message) {
  const input = $(`#${fieldId}`);
  const err = $(`#${errorId}`);
  if (input) {
    if (message) input.setAttribute('aria-invalid', 'true');
    else input.removeAttribute('aria-invalid');
  }
  if (err) {
    err.textContent = message || '';
    err.hidden = !message;
  }
}
function setVaultFormFeedback(message, isError = false) {
  const el = $('#vault-form-feedback');
  if (!el) return;
  el.textContent = message || '';
  el.classList.toggle('is-error', Boolean(isError));
  el.hidden = !message;
}
function clearVaultFormValidation() {
  setVaultFieldError('vault-key', 'vault-key-error', '');
  setVaultFieldError('vault-value', 'vault-value-error', '');
  setVaultFormFeedback('');
}
function resetVaultFormMode() {
  const form = $('#vault-form');
  const title = $('#vault-form-title');
  const submit = $('#vault-submit');
  const cancel = $('#vault-form-reset');
  const valueInput = $('#vault-value');
  const toggleBtn = $('#vault-value-toggle');
  if (form) form.reset();
  if (title) title.textContent = 'Add / Update secret';
  if (submit) submit.textContent = 'Save secret';
  if (cancel) cancel.hidden = true;
  if (valueInput) valueInput.type = 'password';
  if (toggleBtn) {
    toggleBtn.textContent = 'Show';
    toggleBtn.setAttribute('aria-pressed', 'false');
    toggleBtn.setAttribute('aria-label', 'Show entered secret value');
  }
  clearVaultFormValidation();
}
function prefillVaultForm(item) {
  const keyInput = $('#vault-key');
  const valueInput = $('#vault-value');
  const labelInput = $('#vault-label');
  const scopeInput = $('#vault-scope');
  const descInput = $('#vault-description');
  const title = $('#vault-form-title');
  const submit = $('#vault-submit');
  const cancel = $('#vault-form-reset');
  const keyVal = String(item?.key || '');
  if (keyInput) keyInput.value = keyVal;
  if (labelInput) labelInput.value = String(item?.label || '');
  if (scopeInput) scopeInput.value = String(item?.scope || '');
  if (descInput) descInput.value = String(item?.description || '');
  if (valueInput) {
    valueInput.value = '';
    valueInput.type = 'password';
  }
  const toggleBtn = $('#vault-value-toggle');
  if (toggleBtn) {
    toggleBtn.textContent = 'Show';
    toggleBtn.setAttribute('aria-pressed', 'false');
    toggleBtn.setAttribute('aria-label', 'Show entered secret value');
  }
  if (title) title.textContent = keyVal ? `Update secret: ${keyVal}` : 'Add / Update secret';
  if (submit) submit.textContent = keyVal ? 'Update secret' : 'Save secret';
  if (cancel) cancel.hidden = false;
  clearVaultFormValidation();
  valueInput?.focus();
}
function formatVaultUpdated(item) {
  if (item?.updated_at) return String(item.updated_at);
  if (typeof item?.updated_ms === 'number' && Number.isFinite(item.updated_ms)) {
    return new Date(item.updated_ms).toLocaleString();
  }
  return '';
}
async function loadVaultView({preserveStatus = false} = {}) {
  const listEl = $('#vault-list');
  const emptyEl = $('#vault-empty');
  const emptyTextEl = $('#vault-empty-text');
  const tableEl = $('#vault-table');
  const countEl = $('#vault-count');
  if (!listEl) return;
  const scopeInput = $('#vault-scope-filter');
  const scope = scopeInput ? scopeInput.value.trim() : '';
  if (!preserveStatus) showVaultStatus('');
  const url = scope ? `/api/vault?scope=${encodeURIComponent(scope)}` : '/api/vault';
  let data;
  try {
    data = await api(url);
  } catch (err) {
    showVaultError(err?.message || 'Failed to load vault secrets.');
    return;
  }
  const secrets = Array.isArray(data?.secrets) ? data.secrets : [];
  if (countEl) {
    countEl.textContent = `${secrets.length} ${secrets.length === 1 ? 'secret' : 'secrets'}`;
  }
  listEl.innerHTML = '';
  if (secrets.length === 0) {
    if (tableEl) tableEl.hidden = true;
    if (emptyEl) emptyEl.hidden = false;
    if (emptyTextEl) {
      emptyTextEl.textContent = scope
        ? `No secrets found for scope "${scope}".`
        : 'No secrets stored in the Vault yet. Add a credential to store it encrypted at rest.';
    }
    return;
  }
  if (tableEl) tableEl.hidden = false;
  if (emptyEl) emptyEl.hidden = true;
  for (const item of secrets) {
    const tr = document.createElement('tr');
    const keyVal = String(item?.key || '');

    const keyTd = document.createElement('td');
    keyTd.className = 'vault-key-cell';
    keyTd.textContent = keyVal;
    tr.appendChild(keyTd);

    const labelTd = document.createElement('td');
    labelTd.textContent = String(item?.label || '');
    tr.appendChild(labelTd);

    const scopeTd = document.createElement('td');
    const scopeVal = String(item?.scope || '');
    if (scopeVal) {
      const chip = document.createElement('span');
      chip.className = 'vault-scope-chip';
      chip.textContent = scopeVal;
      scopeTd.appendChild(chip);
    }
    tr.appendChild(scopeTd);

    const descTd = document.createElement('td');
    descTd.textContent = String(item?.description || '');
    tr.appendChild(descTd);

    const updatedTd = document.createElement('td');
    updatedTd.textContent = formatVaultUpdated(item);
    tr.appendChild(updatedTd);

    const actionsTd = document.createElement('td');
    actionsTd.className = 'vault-actions-col';
    const actionsWrap = document.createElement('div');
    actionsWrap.className = 'vault-row-actions';

    const updateBtn = document.createElement('button');
    updateBtn.type = 'button';
    updateBtn.textContent = 'Update';
    updateBtn.setAttribute('aria-label', `Update secret ${keyVal}`);
    updateBtn.addEventListener('click', () => prefillVaultForm(item));
    actionsWrap.appendChild(updateBtn);

    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'danger';
    delBtn.textContent = 'Delete';
    delBtn.setAttribute('aria-label', `Delete secret ${keyVal}`);

    const confirmWrap = document.createElement('span');
    confirmWrap.className = 'vault-confirm-group';
    confirmWrap.hidden = true;

    const confirmLabel = document.createElement('span');
    confirmLabel.className = 'vault-confirm-label';
    confirmLabel.textContent = 'Delete?';

    const confirmYes = document.createElement('button');
    confirmYes.type = 'button';
    confirmYes.className = 'danger';
    confirmYes.textContent = 'Confirm';
    confirmYes.setAttribute('aria-label', `Confirm delete secret ${keyVal}`);

    const confirmNo = document.createElement('button');
    confirmNo.type = 'button';
    confirmNo.textContent = 'Cancel';
    confirmNo.setAttribute('aria-label', `Cancel delete secret ${keyVal}`);

    delBtn.addEventListener('click', () => {
      delBtn.hidden = true;
      updateBtn.hidden = true;
      confirmWrap.hidden = false;
      confirmYes.focus();
    });
    confirmNo.addEventListener('click', () => {
      confirmWrap.hidden = true;
      delBtn.hidden = false;
      updateBtn.hidden = false;
      delBtn.focus();
    });
    confirmYes.addEventListener('click', async () => {
      confirmYes.disabled = true;
      confirmNo.disabled = true;
      try {
        await api(`/api/vault/${encodeURIComponent(keyVal)}`, 'DELETE');
        showVaultStatus(`Deleted secret "${keyVal}".`);
        await loadVaultView({preserveStatus: true});
      } catch (err) {
        showVaultError(err?.message || `Failed to delete secret "${keyVal}".`);
        confirmYes.disabled = false;
        confirmNo.disabled = false;
      }
    });

    confirmWrap.appendChild(confirmLabel);
    confirmWrap.appendChild(confirmYes);
    confirmWrap.appendChild(confirmNo);
    actionsWrap.appendChild(delBtn);
    actionsWrap.appendChild(confirmWrap);
    actionsTd.appendChild(actionsWrap);
    tr.appendChild(actionsTd);
    listEl.appendChild(tr);
  }
}
function bindVaultView() {
  $('#vault-refresh')?.addEventListener('click', () => loadVaultView());
  $('#vault-empty-add')?.addEventListener('click', () => {
    $('#vault-key')?.focus();
  });
  $('#vault-form-reset')?.addEventListener('click', () => {
    resetVaultFormMode();
    $('#vault-key')?.focus();
  });
  $('#vault-value-toggle')?.addEventListener('click', () => {
    const input = $('#vault-value');
    const btn = $('#vault-value-toggle');
    if (!input || !btn) return;
    const isHidden = input.type === 'password';
    input.type = isHidden ? 'text' : 'password';
    btn.textContent = isHidden ? 'Hide' : 'Show';
    btn.setAttribute('aria-pressed', String(isHidden));
    btn.setAttribute('aria-label', isHidden ? 'Hide entered secret value' : 'Show entered secret value');
  });
  $('#vault-key')?.addEventListener('input', () => {
    setVaultFieldError('vault-key', 'vault-key-error', '');
  });
  $('#vault-value')?.addEventListener('input', () => {
    setVaultFieldError('vault-value', 'vault-value-error', '');
  });
  $('#vault-filter-form')?.addEventListener('submit', e => {
    e.preventDefault();
    loadVaultView();
  });
  $('#vault-scope-clear')?.addEventListener('click', () => {
    const input = $('#vault-scope-filter');
    if (input) input.value = '';
    loadVaultView();
  });
  $('#vault-form')?.addEventListener('submit', async e => {
    e.preventDefault();
    const form = e.currentTarget;
    const payload = fields(form);
    const key = String(payload.key || '').trim();
    const val = String(payload.value || '');
    clearVaultFormValidation();
    let hasError = false;
    if (!key) {
      setVaultFieldError('vault-key', 'vault-key-error', 'Enter a secret key.');
      hasError = true;
    }
    if (!val) {
      setVaultFieldError('vault-value', 'vault-value-error', 'Enter a secret value.');
      hasError = true;
    }
    if (hasError) {
      setVaultFormFeedback('Fix the highlighted fields before saving.', true);
      if (!key) $('#vault-key')?.focus();
      else $('#vault-value')?.focus();
      return;
    }
    try {
      await api('/api/vault', 'POST', payload);
      resetVaultFormMode();
      showVaultStatus(`Saved secret "${key}".`);
      setVaultFormFeedback(`Saved "${key}".`);
      await loadVaultView({preserveStatus: true});
    } catch (err) {
      const msg = err?.message || `Failed to save secret "${key}".`;
      showVaultError(msg);
      setVaultFormFeedback(msg, true);
    }
  });
}
bindVaultView();

function bindUninstallLocalSkillsDialog() {
  const triggerBtn = $('#settings-uninstall-local-skills-btn');
  const dialog = $('#uninstall-local-skills-dialog');
  const listEl = $('#uninstall-local-skills-list');
  const statusEl = $('#uninstall-local-skills-status');
  const errorEl = $('#uninstall-local-skills-error');
  const confirmBtn = $('#uninstall-local-skills-confirm');
  if (!triggerBtn || !dialog || !listEl || !statusEl || !errorEl || !confirmBtn) return;

  let discoveredSkills = [];

  const updateConfirmState = () => {
    const checked = listEl.querySelectorAll('input[type="checkbox"]:checked').length;
    confirmBtn.disabled = checked === 0;
  };

  const renderPreview = (skills) => {
    discoveredSkills = Array.isArray(skills) ? skills : [];
    listEl.innerHTML = '';
    if (!discoveredSkills.length) {
      listEl.hidden = true;
      statusEl.textContent = tr(
        'dialog.uninstallLocalSkillsEmpty',
        'No AiHead-installed local skills found in allowed user skill roots.',
      );
      statusEl.hidden = false;
      confirmBtn.disabled = true;
      return;
    }
    statusEl.hidden = true;
    listEl.hidden = false;
    const symlinkLabel = tr('dialog.uninstallLocalSkillsSymlinkBadge', 'Symlink (target untouched)');
    const dirLabel = tr('dialog.uninstallLocalSkillsDirBadge', 'Directory');
    for (const item of discoveredSkills) {
      const li = document.createElement('li');
      li.className = 'local-skill-preview-item';

      const label = document.createElement('label');
      label.className = 'local-skill-preview-label';

      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = true;
      cb.value = item.path || '';
      cb.addEventListener('change', updateConfirmState);

      const meta = document.createElement('div');
      meta.className = 'local-skill-preview-meta';

      const head = document.createElement('div');
      head.className = 'local-skill-preview-head';

      const nameSpan = document.createElement('strong');
      nameSpan.className = 'local-skill-preview-name';
      nameSpan.textContent = item.name || '';

      const badge = document.createElement('span');
      badge.className = item.is_symlink ? 'chip local-skill-badge-symlink' : 'chip muted local-skill-badge-dir';
      badge.textContent = item.is_symlink ? symlinkLabel : dirLabel;

      head.append(nameSpan, badge);

      const pathCode = document.createElement('code');
      pathCode.className = 'local-skill-preview-path';
      pathCode.textContent = item.path || '';
      pathCode.title = item.path || '';

      meta.append(head, pathCode);
      label.append(cb, meta);
      li.append(label);
      listEl.append(li);
    }
    updateConfirmState();
  };

  triggerBtn.addEventListener('click', async () => {
    discoveredSkills = [];
    listEl.innerHTML = '';
    listEl.hidden = true;
    errorEl.hidden = true;
    errorEl.textContent = '';
    statusEl.textContent = tr('dialog.uninstallLocalSkillsLoading', 'Scanning local skill roots…');
    statusEl.hidden = false;
    confirmBtn.disabled = true;
    dialog.showModal();
    try {
      const res = await api('/api/mcp/local-skills', 'GET');
      renderPreview(res?.skills || []);
    } catch (err) {
      statusEl.hidden = true;
      errorEl.textContent = err?.message || 'Failed to scan local skills.';
      errorEl.hidden = false;
    }
  });

  confirmBtn.addEventListener('click', async () => {
    const selectedPaths = Array.from(listEl.querySelectorAll('input[type="checkbox"]:checked'))
      .map(cb => cb.value)
      .filter(Boolean);
    if (!selectedPaths.length) return;
    errorEl.hidden = true;
    errorEl.textContent = '';
    confirmBtn.disabled = true;
    statusEl.textContent = tr('dialog.uninstallLocalSkillsRemoving', 'Uninstalling…');
    statusEl.hidden = false;
    try {
      const res = await api('/api/mcp/local-skills/uninstall', 'POST', {
        confirm: true,
        paths: selectedPaths,
      });
      const removedCount = Array.isArray(res?.removed) ? res.removed.length : 0;
      const skippedCount = Array.isArray(res?.skipped) ? res.skipped.length : 0;
      const errList = Array.isArray(res?.errors) ? res.errors : [];
      if (errList.length) {
        errorEl.textContent = errList.map(e => `${e.input || e.path || ''}: ${e.error || 'error'}`).join('; ');
        errorEl.hidden = false;
        const refreshed = await api('/api/mcp/local-skills', 'GET');
        renderPreview(refreshed?.skills || []);
      } else {
        dialog.close();
        notice(
          `Removed ${removedCount} local skill${removedCount === 1 ? '' : 's'}` +
          (skippedCount ? ` (${skippedCount} skipped)` : '') +
          '.',
        );
      }
    } catch (err) {
      statusEl.hidden = true;
      errorEl.textContent = err?.message || 'Failed to uninstall local skills.';
      errorEl.hidden = false;
      updateConfirmState();
    }
  });
}
bindUninstallLocalSkillsDialog();

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('cockpit:langchange', () => {
    try {
      setConnectionStatus(state.connStatus, state.connError);
      renderFleet();
      renderInbox();
      renderPlanList();
      if (centers.detail) renderPlanDetail();
      renderAgentChat();
      renderCrons();
      renderTasks();
      const layoutBtn = $('#layout-toggle');
      if (layoutBtn) layoutBtn.textContent = state.split ? tr('terminals.focusView', 'Focus view') : tr('terminals.splitView', 'Split view');
      const pauseBtn = $('#events-pause');
      if (pauseBtn) pauseBtn.textContent = state.eventsPaused ? tr('btn.resume', 'Resume') : tr('btn.pause', 'Pause');
    } catch { /* Ignore partial DOM states during tests. */ }
  });
}

$('#docs-refresh')?.addEventListener('click', () => loadHelpDocsView(true).catch(e => notice(e.message)));

const docsState = { loaded: false, items: [], active: null };

function escapeDocHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[ch]));
}

function renderSafeMarkdown(markdown) {
  const escaped = escapeDocHtml(markdown);
  const lines = escaped.split(/\r?\n/);
  const out = [];
  let inCode = false;
  let inList = false;
  const closeList = () => { if (inList) { out.push('</ul>'); inList = false; } };
  const inline = s => s
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/\*([^*]+)\*/g, '<em>$1</em>');
  for (const line of lines) {
    if (line.trim().startsWith('```')) {
      closeList();
      if (!inCode) { out.push('<pre><code>'); inCode = true; }
      else { out.push('</code></pre>'); inCode = false; }
      continue;
    }
    if (inCode) { out.push(`${line}\n`); continue; }
    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      closeList();
      const lvl = heading[1].length;
      out.push(`<h${lvl}>${inline(heading[2])}</h${lvl}>`);
      continue;
    }
    const bullet = line.match(/^\s*[-*]\s+(.*)$/);
    if (bullet) {
      if (!inList) { out.push('<ul>'); inList = true; }
      out.push(`<li>${inline(bullet[1])}</li>`);
      continue;
    }
    if (!line.trim()) {
      closeList();
      continue;
    }
    closeList();
    out.push(`<p>${inline(line)}</p>`);
  }
  closeList();
  if (inCode) out.push('</code></pre>');
  return out.join('\n');
}

async function loadHelpDocsView(force = false) {
  const listEl = $('#docs-list');
  if (!listEl) return;
  if (!docsState.loaded || force) {
    listEl.innerHTML = '<p class="empty">Loading guides…</p>';
    const data = await api('/api/docs');
    docsState.items = Array.isArray(data?.docs) ? data.docs : [];
    docsState.loaded = true;
  }
  if (!docsState.items.length) {
    listEl.innerHTML = '<p class="empty">No documentation files found.</p>';
    return;
  }
  listEl.innerHTML = '';
  for (const item of docsState.items) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'docs-item' + (docsState.active === item.filename ? ' is-active' : '');
    btn.setAttribute('role', 'option');
    btn.setAttribute('aria-selected', String(docsState.active === item.filename));
    btn.dataset.filename = item.filename;
    const titleSpan = document.createElement('span');
    titleSpan.className = 'docs-item-title';
    titleSpan.textContent = item.title || item.name;
    const fileSpan = document.createElement('span');
    fileSpan.className = 'docs-item-file';
    fileSpan.textContent = item.filename;
    btn.append(titleSpan, fileSpan);
    btn.addEventListener('click', () => loadHelpDoc(item.filename).catch(e => notice(e.message)));
    listEl.appendChild(btn);
  }
  if (!docsState.active) {
    const initial = docsState.items.find(d => d.filename === 'README.md') || docsState.items[0];
    if (initial) await loadHelpDoc(initial.filename);
  }
}

async function loadHelpDoc(filename) {
  const titleEl = $('#docs-title');
  const fileEl = $('#docs-filename');
  const contentEl = $('#docs-content');
  if (!contentEl) return;
  docsState.active = filename;
  $$('#docs-list .docs-item').forEach(btn => {
    const active = btn.dataset.filename === filename;
    btn.classList.toggle('is-active', active);
    btn.setAttribute('aria-selected', String(active));
  });
  if (titleEl) titleEl.textContent = 'Loading…';
  if (fileEl) fileEl.textContent = filename;
  const doc = await api(`/api/docs/${encodeURIComponent(filename)}`);
  if (titleEl) titleEl.textContent = doc.title || doc.name || filename;
  if (fileEl) fileEl.textContent = doc.filename || filename;
  contentEl.innerHTML = renderSafeMarkdown(doc.content || '');
}

// --- Cross-Harness Memory view ---
function showMemoryError(message) {
  const el = $('#memory-error');
  if (!el) return;
  el.textContent = message || '';
  el.hidden = !message;
}

function renderMemoryDrawers(drawers) {
  const list = $('#memory-list');
  if (!list) return;
  list.textContent = '';
  if (!drawers || !drawers.length) {
    const empty = document.createElement('p');
    empty.className = 'settings-hint';
    empty.textContent = 'No memory drawers found.';
    list.appendChild(empty);
    return;
  }
  for (const d of drawers) {
    const details = document.createElement('details');
    details.className = 'memory-item';
    const summary = document.createElement('summary');
    const title = document.createElement('strong');
    title.textContent = d.title || (d.content || '').split('\n')[0].slice(0, 72) || d.id;
    const meta = document.createElement('span');
    meta.className = 'memory-item-meta';
    meta.textContent = `[${d.wing}/${d.room}]${(d.tags && d.tags.length) ? ' #' + d.tags.join(' #') : ''}`;
    summary.appendChild(title);
    summary.appendChild(meta);
    details.appendChild(summary);

    const pre = document.createElement('pre');
    pre.className = 'memory-item-content';
    pre.textContent = d.content || '';
    details.appendChild(pre);

    const actions = document.createElement('div');
    actions.className = 'button-row';
    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'danger';
    delBtn.textContent = 'Delete';
    delBtn.addEventListener('click', async () => {
      const ok = await confirmDeletion(`Delete memory drawer "${title.textContent}"?`);
      if (!ok) return;
      try {
        showMemoryError('');
        await api(`/api/memory/${encodeURIComponent(d.id)}`, { method: 'DELETE' });
        await loadMemoryView();
      } catch (err) {
        showMemoryError(err.message);
      }
    });
    actions.appendChild(delBtn);
    details.appendChild(actions);
    list.appendChild(details);
  }
}

function populateMemoryFilters(rooms) {
  const wingSel = $('#memory-wing-filter');
  const roomSel = $('#memory-room-filter');
  if (!wingSel || !roomSel) return;
  const curWing = wingSel.value;
  const curRoom = roomSel.value;
  const wings = [...new Set((rooms || []).map(r => r.wing))];
  const roomNames = [...new Set((rooms || []).map(r => r.room))];
  wingSel.textContent = '';
  const allW = document.createElement('option');
  allW.value = '';
  allW.textContent = 'All wings';
  wingSel.appendChild(allW);
  for (const w of wings) {
    const opt = document.createElement('option');
    opt.value = w;
    opt.textContent = w;
    wingSel.appendChild(opt);
  }
  wingSel.value = wings.includes(curWing) ? curWing : '';

  roomSel.textContent = '';
  const allR = document.createElement('option');
  allR.value = '';
  allR.textContent = 'All rooms';
  roomSel.appendChild(allR);
  for (const r of roomNames) {
    const opt = document.createElement('option');
    opt.value = r;
    opt.textContent = r;
    roomSel.appendChild(opt);
  }
  roomSel.value = roomNames.includes(curRoom) ? curRoom : '';
}

async function loadMemoryView() {
  showMemoryError('');
  const statusEl = $('#memory-status');
  const overview = await api('/api/memory');
  const st = overview.status || {};
  if (statusEl) {
    statusEl.textContent = `${st.drawer_count || 0} drawers across ${st.wing_count || 0} wings / ${st.room_count || 0} rooms (${st.journal_mode || 'sqlite'}).`;
  }
  populateMemoryFilters(overview.rooms || []);
  const q = ($('#memory-search-input')?.value || '').trim();
  const wing = $('#memory-wing-filter')?.value || '';
  const room = $('#memory-room-filter')?.value || '';
  if (q || wing || room) {
    const params = new URLSearchParams({ q, limit: '50' });
    if (wing) params.set('wing', wing);
    if (room) params.set('room', room);
    const res = await api(`/api/memory/search?${params.toString()}`);
    renderMemoryDrawers(res.drawers || []);
  } else {
    renderMemoryDrawers(overview.drawers || []);
  }
}

$('#memory-refresh')?.addEventListener('click', () => loadMemoryView().catch(e => showMemoryError(e.message)));
$('#memory-wing-filter')?.addEventListener('change', () => loadMemoryView().catch(e => showMemoryError(e.message)));
$('#memory-room-filter')?.addEventListener('change', () => loadMemoryView().catch(e => showMemoryError(e.message)));
$('#memory-search-form')?.addEventListener('submit', e => {
  e.preventDefault();
  loadMemoryView().catch(err => showMemoryError(err.message));
});
$('#memory-add-form')?.addEventListener('submit', async e => {
  e.preventDefault();
  const content = $('#memory-add-content')?.value || '';
  const title = $('#memory-add-title')?.value || '';
  const wing = $('#memory-add-wing')?.value || 'general';
  const room = $('#memory-add-room')?.value || 'notes';
  const rawTags = $('#memory-add-tags')?.value || '';
  const tags = rawTags.split(',').map(t => t.trim()).filter(Boolean);
  try {
    showMemoryError('');
    await api('/api/memory', {
      method: 'POST',
      body: JSON.stringify({ content, title, wing, room, source: 'ui', tags }),
    });
    if ($('#memory-add-content')) $('#memory-add-content').value = '';
    if ($('#memory-add-title')) $('#memory-add-title').value = '';
    if ($('#memory-add-tags')) $('#memory-add-tags').value = '';
    await loadMemoryView();
  } catch (err) {
    showMemoryError(err.message);
  }
});
