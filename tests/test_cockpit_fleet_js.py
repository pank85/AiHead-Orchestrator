import shutil
import subprocess
from pathlib import Path

import pytest


def _extract_path_basename_js() -> str:
    term = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/terminal.js"
    source = term.read_text()
    start = source.index("export function pathBasename(")
    end = source.index("export function withQueryParams(")
    return source[start:end].replace("export function ", "function ", 1)


def test_cockpit_fleet_host_grouping_and_filters():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise Fleet host grouping JavaScript")

    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    fleet_js = source[
        source.index("const fleetCollapsedHosts = new Set();") : source.index(
            "async function refreshFleet() {"
        )
    ]
    script = (
        """
const assert = require('node:assert/strict');
function makeEl(tag = 'div') {
  const el = {
    tagName: tag.toUpperCase(),
    tag,
    className: '',
    textContent: '',
    title: '',
    value: '',
    checked: false,
    open: false,
    hidden: false,
    style: {},
    dataset: {},
    attrs: {},
    children: [],
    options: [],
    listeners: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) {
      this.children = [...nodes];
      if (this.tagName === 'SELECT') this.options = [...nodes];
    },
    add(opt) {
      this.children.push(opt);
      if (this.tagName === 'SELECT') this.options.push(opt);
    },
    addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); },
    dispatch(type) { for (const fn of this.listeners[type] || []) fn({target: this}); },
  };
  return el;
}
const dom = {
  '#fleet-list': makeEl('div'),
  '#fleet-search': makeEl('input'),
  '#show-finished': makeEl('input'),
  '#fleet-count': makeEl('span'),
  '#worker-parent': makeEl('select'),
};
const $ = sel => dom[sel] ??= makeEl('div');
const document = {
  createElement: tag => makeEl(tag),
  createTextNode: val => ({nodeType: 3, textContent: String(val)}),
};
class Option {
  constructor(label, value = label) { this.label = label; this.value = value; }
}
const text = (tag, value, className = '') => {
  const el = makeEl(tag);
  el.textContent = String(value ?? '');
  if (className) el.className = className;
  return el;
};
const addr = t => String(t.address ?? t.id ?? '');
const label = t => String(t.name || addr(t));
const finished = t => t.state === 'finished' || t.finished === true || t.exit_code != null;
const status = t => String(t.status?.state || t.state || 'idle').toLowerCase();
const harnessOf = () => 'shell';
const harnessIcon = () => makeEl('span');
const modelEffortOf = () => '';
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;
// Stubs for app.js helpers referenced by renderFleet but defined outside the extracted slice.
const opened = [];
const openTerminal = id => opened.push(id);
const notices = [];
const notice = msg => notices.push(msg);
const closeSession = async () => {};
const action = fn => async event => { try { await fn(event); } catch (error) { notice(error.message); } };
const state = {
  terminals: [],
  selected: 't-local-head',
  conn: 'local',
  connections: [{id: 'local', name: 'Local', kind: 'local'}],
  machines: [],
};
"""
        + _extract_path_basename_js()
        + "\n"
        + fleet_js
        + """
// 1. Multi-host grouping: local host first, then remote peers alphabetically
state.terminals = [
  {
    address: 'z1', name: 'Zeta Worker', machine: 'zeta-box',
    state: 'live', status: {state: 'idle'},
  },
  {
    address: 'alpha-box/a1', name: 'Alpha Worker',
    state: 'live', status: {state: 'blocked'},
  },
  {
    address: 't-local-child', name: 'Local Child', parent: 't-local-head',
    state: 'live', status: {state: 'working'},
  },
  {
    address: 't-local-head', name: 'Local Head', state: 'live',
    labels: {'aihead.role': 'head'}, status: {state: 'working'},
  },
  {address: 't-local-fin', name: 'Done Local', state: 'finished', exit_code: 0},
];
renderFleet();
const groups = $('#fleet-list').children;
assert.deepEqual(
  groups.map(g => g.dataset.host),
  ['local', 'local / alpha-box', 'local / zeta-box'],
);
assert.deepEqual(
  groups.map(g => g.dataset.peer || ''),
  ['', 'alpha-box', 'zeta-box'],
);
assert.equal(groups.every(g => !g.className.includes('is-single-host')), true);
assert.equal(groups[0].className.includes('is-local'), true);
assert.equal(groups[1].className.includes('is-peer'), true);
assert.equal(groups[1].className.includes('has-attention'), true);
assert.equal(groups[2].className.includes('has-attention'), false);

// Peer header includes a clear 'peer' role badge before count
const roleOf = g => g.children[0].children.find(c => c.className === 'fleet-host-role');
const countOf = g => g.children[0].children.find(c => c.className === 'fleet-host-count');
assert.equal(roleOf(groups[0]), undefined);
assert.equal(roleOf(groups[1])?.textContent, 'peer');

// Check counts, parent->child ordering, selection, and click behavior
assert.equal(countOf(groups[0]).textContent, '2');
// Each row is a div.fleet-row-item wrapper: child 0 is the .fleet-row button, child 1 the close button.
const items = groups[0].children[1].children;
assert.equal(items.length, 2);
assert.equal(items.every(i => i.className === 'fleet-row-item' && i.children.length === 2), true);
const localRows = items.map(i => i.children[0]);
assert.equal(localRows.every(r => r.tagName === 'BUTTON' && r.className.startsWith('fleet-row')), true);
assert.equal(localRows[0].title, 't-local-head');
assert.equal(localRows[0].className.includes('selected'), true);
assert.equal(localRows[1].title, 't-local-child');
assert.notEqual(localRows[1].style.paddingLeft, localRows[0].style.paddingLeft);

// Close control: real button sibling (not nested in the row), labelled for a11y, wired via action().
const closes = items.map(i => i.children[1]);
for (const close of closes) {
  assert.equal(close.tagName, 'BUTTON');
  assert.equal(close.type, 'button');
  assert.equal(close.className, 'fleet-row-close');
  assert.equal(localRows.includes(close), false);
  assert.equal(localRows.some(r => r.children.includes(close)), false);
}
assert.equal(closes[0].title, 'Close Local Head');
assert.equal(closes[0].getAttribute('aria-label'), 'Close Local Head');
assert.equal(closes[1].title, 'Close Local Child');
assert.equal(closes[1].getAttribute('aria-label'), 'Close Local Child');
assert.equal(typeof closes[0].onclick, 'function');
assert.deepEqual(notices, []);

localRows[1].onclick();
assert.deepEqual(opened, ['t-local-child']);

// 2. Collapsing a host persists across re-renders, while search auto-expands matches
groups[2].open = false;
groups[2].dispatch('toggle');
renderFleet();
assert.equal($('#fleet-list').children[2].open, false);

$('#fleet-search').value = 'zeta-box';
renderFleet();
assert.equal($('#fleet-list').children.length, 1);
assert.equal($('#fleet-list').children[0].dataset.host, 'local / zeta-box');
assert.equal($('#fleet-list').children[0].open, true);

// Search also matches combined '<host> / <peer>' label
$('#fleet-search').value = 'local / alpha-box';
renderFleet();
assert.equal($('#fleet-list').children.length, 1);
assert.equal($('#fleet-list').children[0].dataset.peer, 'alpha-box');

// Clearing search restores collapsed preference
$('#fleet-search').value = '';
renderFleet();
assert.equal($('#fleet-list').children[2].open, false);

// 3. Showing finished terminals renders Finished sub-group under its host
$('#show-finished').checked = true;
renderFleet();
const localGroupWithFin = $('#fleet-list').children[0];
assert.equal(countOf(localGroupWithFin).textContent, '3');
const finSub = localGroupWithFin.children[1].children.find(
  c => c.className === 'fleet-finished-group',
);
assert.ok(finSub);
assert.equal(finSub.children[0].textContent, 'Finished  1');
$('#show-finished').checked = false;

// 4. Single-host mode uses active connection name and adds is-single-host class
state.conn = 'gpu';
state.connections = [
  {id: 'local', name: 'Local', kind: 'local'},
  {id: 'gpu', name: 'GPU Box', kind: 'ssh'},
];
state.terminals = [
  {address: 'g1', name: 'GPU Agent', state: 'live', status: {state: 'working'}},
];
renderFleet();
assert.equal($('#fleet-list').children.length, 1);
assert.equal($('#fleet-list').children[0].dataset.host, 'GPU Box');
assert.equal($('#fleet-list').children[0].className.includes('is-single-host'), true);

// 5. Remote active host + peer displays '<host> / <peer>' and puts primary host first
state.terminals = [
  {
    address: 'win-peer/w1', name: 'Win Worker', machine: 'win-peer',
    state: 'live', status: {state: 'idle'},
  },
  {address: 'g1', name: 'GPU Agent', state: 'live', status: {state: 'working'}},
];
renderFleet();
assert.deepEqual(
  $('#fleet-list').children.map(g => g.dataset.host),
  ['GPU Box', 'GPU Box / win-peer'],
);
assert.equal($('#fleet-list').children[0].className.includes('is-local'), true);
assert.equal($('#fleet-list').children[1].className.includes('is-peer'), true);
"""
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_cockpit_agent_chat_refresh_state_bugs():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise AgentChat refresh JavaScript")

    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    fn_js = source[
        source.index("async function refreshAgentChat(") : source.index(
            "$('#agent-chat-refresh').onclick"
        )
    ]
    script = (
        """
const assert = require('node:assert/strict');
let connectionGeneration = 1;
const agentChat = {
  messages: [],
  sessions: [],
  selected: '',
  renderedSelection: null,
  defaultSession: null,
  error: '',
  flight: null,
  flightForced: false,
  pendingForce: false,
  sending: false,
  key: '',
  seen: new Set(),
};
let renders = 0;
let badgeUpdates = 0;
const dom = {'#view-agent-chat': {hidden: true}};
const $ = sel => dom[sel];
const renderAgentChat = () => { renders += 1; };
const markAgentChatRead = () => {};
const agentChatBadge = () => { badgeUpdates += 1; };

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return {promise, resolve, reject};
}

let apiImpl = async () => ({messages: [], sessions: [], default_session: null, error: ''});
const api = (...args) => apiImpl(...args);
"""
        + fn_js
        + """
(async () => {
  // 1. Transient error resets agentChat.key so identical recovery payload re-renders & clears error
  const payload = {
    messages: [{id: 'm1', session_id: 's1'}],
    sessions: [{id: 's1', live: true}],
    default_session: 's1',
    error: '',
  };
  apiImpl = async () => payload;
  await refreshAgentChat(false);
  assert.equal(renders, 1);
  assert.equal(agentChat.error, '');
  assert.notEqual(agentChat.key, '');

  apiImpl = async () => { throw new Error('temporary network drop'); };
  await refreshAgentChat(false);
  assert.equal(renders, 2);
  assert.equal(agentChat.error, 'temporary network drop');
  assert.equal(agentChat.key, '');

  apiImpl = async () => payload;
  await refreshAgentChat(false);
  assert.equal(renders, 3);
  assert.equal(agentChat.error, '');

  // 2. Old flight finishing after switchConnection does not clobber newer flight
  const oldReq = deferred();
  const newReq = deferred();
  apiImpl = () => oldReq.promise;
  const oldFlight = refreshAgentChat(false);
  assert.ok(agentChat.flight);

  // Simulate switchConnection()
  connectionGeneration += 1;
  agentChat.flight = null;
  agentChat.flightForced = false;
  agentChat.pendingForce = false;

  apiImpl = () => newReq.promise;
  const newFlight = refreshAgentChat(true);
  const activeFlight = agentChat.flight;
  assert.ok(activeFlight);

  oldReq.resolve({messages: [], sessions: [], default_session: null, error: ''});
  await oldFlight;
  assert.equal(agentChat.flight, activeFlight);
  assert.equal(agentChat.flightForced, true);

  newReq.resolve(payload);
  await newFlight;
  assert.equal(agentChat.flight, null);

  // 3. Force-refresh during an in-flight non-force poll queues a fresh ?refresh=true request
  const calls = [];
  const pollReq = deferred();
  const forceReq = deferred();
  apiImpl = (url) => {
    calls.push(url);
    return calls.length === 1 ? pollReq.promise : forceReq.promise;
  };
  const p1 = refreshAgentChat(false);
  const p2 = refreshAgentChat(true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0], '/api/agent-chat');

  pollReq.resolve(payload);
  // Wait microtasks so the loop launches the queued force refresh
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(calls, ['/api/agent-chat', '/api/agent-chat?refresh=true']);

  forceReq.resolve({...payload, messages: [{id: 'm2', session_id: 's1'}]});
  await Promise.all([p1, p2]);
  assert.equal(agentChat.messages[0].id, 'm2');
  assert.equal(agentChat.flight, null);
})().catch(err => { console.error(err); process.exit(1); });
"""
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_cockpit_missing_skills_banner_lists_unique_skills():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise missing-skills banner JavaScript")

    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    html = (
        Path(__file__).resolve().parents[1]
        / "src/herdr_master/cockpit/static/index.html"
    ).read_text()
    assert 'id="terminal-skills-dismiss"' in html
    assert 'data-i18n="btn.dismiss"' in html

    source = app.read_text()
    fn_js = source[
        source.index("function renderTerminalSkillWarning(") : source.index(
            "let terminalSkillCheck;"
        )
    ]
    dismiss_js = source[
        source.index("$('#terminal-skills-dismiss')?.addEventListener(") : source.index(
            "function renderHostCapabilities("
        )
    ]
    script = (
        """
const assert = require('node:assert/strict');
const store = new Map();
const localStorage = {
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
};
const listeners = {};
const dom = {
  '#terminal-skills-message': {textContent: ''},
  '#terminal-skills-warning': {hidden: true},
  '#terminal-skills-dismiss': {
    addEventListener(ev, fn) { listeners[ev] = fn; },
  },
};
const $ = sel => dom[sel];
const state = {views: new Map()};
const requestAnimationFrame = fn => fn();
"""
        + fn_js
        + dismiss_js
        + """
renderTerminalSkillWarning({
  missing_skills: {claude: ['herdr-master'], codex: ['herdr-master']},
});
assert.equal(dom['#terminal-skills-warning'].hidden, false);
assert.equal(
  dom['#terminal-skills-message'].textContent,
  'AiHead skill is missing on the host (herdr-master) for claude, codex.',
);

renderTerminalSkillWarning({
  missing_skills: {claude: ['aihead', 'ergo'], codex: ['ergo', 'council']},
});
assert.equal(dom['#terminal-skills-warning'].hidden, false);
assert.equal(
  dom['#terminal-skills-message'].textContent,
  'AiHead skills are missing on the host (aihead, ergo, council) for claude, codex.',
);

renderTerminalSkillWarning({missing_skills: {}});
assert.equal(dom['#terminal-skills-warning'].hidden, true);
assert.equal(dom['#terminal-skills-message'].textContent, '');

// Show again, then dismiss and verify persistence in localStorage.
renderTerminalSkillWarning({missing_skills: {claude: ['aihead']}});
assert.equal(dom['#terminal-skills-warning'].hidden, false);
assert.equal(typeof listeners.click, 'function');
listeners.click();
assert.equal(dom['#terminal-skills-warning'].hidden, true);
assert.equal(dom['#terminal-skills-message'].textContent, '');
assert.equal(store.get('cockpit.terminalSkillsWarningDismissed'), 'true');

// Subsequent refreshes stay hidden while dismissed.
renderTerminalSkillWarning({missing_skills: {claude: ['aihead', 'ergo']}});
assert.equal(dom['#terminal-skills-warning'].hidden, true);
assert.equal(dom['#terminal-skills-message'].textContent, '');
"""
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_cockpit_quick_keys_ctrl_sticky_modifier():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise quick-keys sticky Ctrl JavaScript")

    term = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/terminal.js"
    term_source = term.read_text()
    ctrl_helper = term_source[
        term_source.index("export function applyCtrlModifier(") : term_source.index(
            "export class TerminalPane {"
        )
    ].replace("export function ", "function ", 1)

    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    app_source = app.read_text()
    quick_keys_js = app_source[
        app_source.index("$('#quick-keys').onclick=") : app_source.index("$('#interrupt').onclick=")
    ]

    script = (
        """
const assert = require('node:assert/strict');
const sentActions = [];
let termFocused = 0;
const ctrlBtn = {
  attrs: {'aria-pressed': 'false'},
  setAttribute(k, v) { this.attrs[k] = String(v); },
  getAttribute(k) { return this.attrs[k]; },
  closest(sel) { return sel.includes('data-modifier="ctrl"') ? this : null; },
};
const quickKeys = {
  onclick: null,
  listeners: {},
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); },
};
const $ = sel => (sel === '#quick-keys' ? quickKeys : sel === '#quick-key-ctrl' ? ctrlBtn : null);
const action = fn => fn;
const state = {
  selected: 't1',
  views: new Map([['t1', {term: {focus() { termFocused += 1; }}}]]),
};
async function terminalAction(endpoint, body) {
  sentActions.push([endpoint, body]);
}
"""
        + ctrl_helper
        + "\n"
        + quick_keys_js
        + """
(async () => {
  // 1. Toggle sticky Ctrl ON via pointer click -> focuses terminal, sets aria-pressed=true.
  await quickKeys.onclick({target: ctrlBtn, detail: 1});
  assert.equal(ctrlBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(termFocused, 1);

  // 2. Typing 'c' in terminal converts to Ctrl+C (0x03) and clears sticky Ctrl.
  assert.equal(consumeStickyCtrlInput('c'), '\\x03');
  assert.equal(ctrlBtn.getAttribute('aria-pressed'), 'false');
  assert.equal(consumeStickyCtrlInput('c'), 'c');

  // 3. Toggle sticky Ctrl ON via keyboard (detail=0) -> does not steal focus;
  //    then clicking Arrow Left sends ['ctrl+left'] and clears sticky Ctrl.
  await quickKeys.onclick({target: ctrlBtn, detail: 0});
  assert.equal(ctrlBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(termFocused, 1);

  const leftBtn = {
    dataset: {keys: 'left'},
    closest(sel) { return sel.includes('data-keys') ? this : null; },
  };
  await quickKeys.onclick({target: leftBtn, detail: 1});
  assert.deepEqual(sentActions.at(-1), ['keys', {keys: ['ctrl+left']}]);
  assert.equal(ctrlBtn.getAttribute('aria-pressed'), 'false');

  // 4. Toggle sticky Ctrl ON then click Ctrl+C -> does not double-prefix ctrl+.
  await quickKeys.onclick({target: ctrlBtn, detail: 0});
  const ctrlCBtn = {
    dataset: {keys: 'ctrl+c'},
    closest(sel) { return sel.includes('data-keys') ? this : null; },
  };
  await quickKeys.onclick({target: ctrlCBtn, detail: 1});
  assert.deepEqual(sentActions.at(-1), ['keys', {keys: ['ctrl+c']}]);
  assert.equal(ctrlBtn.getAttribute('aria-pressed'), 'false');

  // 5. mousedown on modifier/key buttons prevents focus steal from terminal.
  let prevented = false;
  for (const fn of quickKeys.listeners.mousedown || []) {
    fn({target: leftBtn, preventDefault() { prevented = true; }});
  }
  assert.equal(prevented, true);
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_cockpit_fast_aihead_button_launches_with_defaults():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Fast AiHead launch JavaScript")

    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    folder_js = source[
        source.index("const folderDialog=$('#folder-dialog')") : source.index(
            "async function loadLauncherData() {"
        )
    ]
    script = (
        """
const assert = require('node:assert/strict');
function makeEl(tag = 'div') {
  return {
    tagName: tag.toUpperCase(), className: '', textContent: '', value: '', open: false, disabled: false,
    contains: () => false, listeners: {},
    append() {}, replaceChildren() {}, focus() {}, showModal() { this.open = true; },
    close() { this.open = false; for (const fn of this.listeners.close || []) fn(); },
    addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); },
  };
}
const dom = {};
const state = {experts: []};
const $ = sel => dom[sel] ??= makeEl(sel === '#folder-dialog' ? 'dialog' : 'div');
const document = {activeElement: null, createElement: tag => makeEl(tag)};
const text = (tag, value, className) => Object.assign(makeEl(tag), {textContent: String(value ?? ''), className});
const opened = [];
const notices = [];
const notice = msg => notices.push(msg);
let refreshes = 0;
const refreshFleet = async () => { refreshes += 1; };
const openTerminal = address => opened.push(address);
const action = fn => async event => { try { await fn(event); } catch (error) { notice(error.message); } };
const calls = [];
let reply = {address: 'aihead-1', state: 'ready'};
const api = async (url, method = 'GET', body) => {
  calls.push({url, method, body});
  if (url.startsWith('/api/folders/browse')) {
    const path = new URL(url, 'http://x').searchParams.get('path');
    return {path: path || '/home/me', parent: null, directories: [{name: 'proj', path: '/home/me/proj'}]};
  }
  if (reply instanceof Error) throw reply;
  return reply;
};
URLSearchParams = class { constructor(init) { this.map = new Map(typeof init === 'string' ? init.split('&').filter(Boolean).map(kv => kv.split('=')) : Object.entries(init || {})); }
  get(k) { return this.map.get(k) ?? null; }
  toString() { return [...this.map].map(([k, v]) => k + '=' + v).join('&'); } };
"""
        + folder_js
        + """
// 1. Clicking the Fast AiHead button opens the folder dialog at the browse roots.
(async () => {
await $('#fast-aihead-open').onclick({});
assert.equal($('#folder-dialog').open, true);
assert.equal(calls[0].url, '/api/folders/browse?');
assert.equal($('#folder-use').disabled, false);

// 2. Confirming the folder posts ensure with exactly {cwd} and no other launch keys.
await $('#folder-use').onclick();
const ensure = calls.find(c => c.url === '/api/aihead/ensure');
assert.deepEqual(ensure, {url: '/api/aihead/ensure', method: 'POST', body: {cwd: '/home/me'}});
assert.equal($('#folder-dialog').open, false);
assert.equal(refreshes, 1);
assert.deepEqual(opened, ['aihead-1']);
assert.equal($('#fast-aihead-open').disabled, false);
assert.deepEqual(notices, []);

// 3. A server error is surfaced verbatim and the button is re-enabled.
await dom['#fast-aihead-open'].onclick({});
reply = new Error('Working directory does not exist');
await $('#fast-aihead-open').onclick({});
$('#fast-aihead-open').disabled = true;
await $('#folder-use').onclick();
assert.deepEqual(notices, ['Working directory does not exist']);
assert.equal($('#fast-aihead-open').disabled, false);
assert.equal(refreshes, 1);
assert.deepEqual(opened, ['aihead-1']);
assert.equal($('#folder-dialog').open, false);

// 4. Cancelling the dialog drops fast-launch mode: the next folder-use resumes the spawn form.
const cwdField = {value: '', dispatched: [], dispatchEvent(e) { this.dispatched.push(e.type); }};
dom['#spawn-form'] = {elements: {cwd: cwdField}};
await $('#fast-aihead-open').onclick({});
$('#folder-dialog').close();
await $('#folder-browse').onclick();
await $('#folder-use').onclick();
assert.equal(calls.filter(c => c.url === '/api/aihead/ensure').length, 2);
assert.equal(cwdField.value, '/home/me');
assert.deepEqual(cwdField.dispatched, ['input']);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_cockpit_quick_harness_and_recent_folders():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise Quick harness & recent folders JavaScript")

    root = Path(__file__).resolve().parents[1]
    app = root / "src/herdr_master/cockpit/static/app.js"
    i18n = root / "src/herdr_master/cockpit/static/i18n.js"
    source = app.read_text()
    folder_js = source[
        source.index("const folderDialog=$('#folder-dialog')") : source.index(
            "async function loadLauncherData() {"
        )
    ]
    script = (
        """
const assert = require('node:assert/strict');
const store = new Map();
global.localStorage = {
  getItem: k => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: k => { store.delete(k); },
};
function makeEl(tag = 'div') {
  return {
    tagName: tag.toUpperCase(), className: '', textContent: '', title: '', value: '',
    open: false, disabled: false, hidden: false, dataset: {}, children: [],
    contains: () => false, listeners: {},
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    focus() { this.focused = true; },
    showModal() { this.open = true; },
    close() { this.open = false; for (const fn of this.listeners.close || []) fn(); },
    addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); },
  };
}
const dom = {};
const state = {experts: [], harnesses: {}};
const $ = sel => dom[sel] ??= makeEl(sel === '#folder-dialog' ? 'dialog' : 'div');
const document = {activeElement: null, createElement: tag => makeEl(tag)};
const text = (tag, value, className) => Object.assign(makeEl(tag), {textContent: String(value ?? ''), className});
const opened = [];
const notices = [];
const notice = msg => notices.push(msg);
const refreshFleet = async () => {};
const openTerminal = address => opened.push(address);
const action = fn => async event => { try { await fn(event); } catch (error) { notice(error.message); } };
const calls = [];
const api = async (url, method = 'GET', body) => {
  calls.push({url, method, body});
  if (url.startsWith('/api/folders/browse')) {
    return {path: '/home/me/proj', parent: null, directories: []};
  }
  return {address: 'term-1', state: 'ready'};
};
URLSearchParams = class { constructor(init) { this.map = new Map(Object.entries(init || {})); }
  toString() { return [...this.map].map(([k, v]) => k + '=' + v).join('&'); } };
"""
        + folder_js
        + """
(async () => {
  // 1. Opening Quick populates fallback plain harness buttons.
  await $('#fast-aihead-open').onclick({});
  assert.deepEqual(
    $('#folder-quick-harnesses').children.map(b => b.dataset.fastHarness),
    ['agy', 'pi', 'claude', 'codex', 'opencode', 'hermes', 'kilo'],
  );

  // 2. Skill & Expert fast-launch always use their default harness (no kind/harness override).
  $('#folder-path-input').value = '/home/me/alpha';
  await runFastLaunch({skill: 'aihead'});
  assert.deepEqual(calls.at(-1), {url: '/api/aihead/ensure', method: 'POST', body: {cwd: '/home/me/alpha'}});

  $('#folder-path-input').value = '/home/me/beta';
  await runFastLaunch({skill: 'ergo'});
  assert.deepEqual(calls.at(-1), {url: '/api/workflows/launch', method: 'POST', body: {cwd: '/home/me/beta', skill: 'ergo', intent: '', allow_standalone: true}});

  $('#folder-path-input').value = '/home/me/gamma';
  await runFastLaunch({expert: 'sql-guru'});
  assert.deepEqual(calls.at(-1), {url: '/api/experts/sql-guru/launch', method: 'POST', body: {cwd: '/home/me/gamma'}});

  // 3. Recent folders: deduplicated, newest first, capped at 5, basename label + full path title.
  for (const p of ['/home/me/delta', '/home/me/epsilon', '/home/me/zeta', '/home/me/beta/']) {
    recordQuickRecentFolder(p);
  }
  const savedRecent = JSON.parse(localStorage.getItem('cockpit.quick.recentFolders'));
  assert.deepEqual(savedRecent, ['/home/me/beta', '/home/me/zeta', '/home/me/epsilon', '/home/me/delta', '/home/me/gamma']);

  // Re-opening Quick renders catalog harnesses and recent folder buttons.
  state.harnesses = {codex: {}, pi: {}};
  await $('#fast-aihead-open').onclick({});
  const recentBtns = $('#folder-quick-recent').children;
  assert.equal(recentBtns.length, 5);
  assert.equal(recentBtns[0].title, '/home/me/beta');
  assert.equal(recentBtns[0].children[0].textContent, 'beta');
  assert.equal($('#folder-quick-recent-group').hidden, false);

  // Clicking a recent folder button fills the folder input.
  recentBtns[1].onclick();
  assert.equal($('#folder-path-input').value, '/home/me/zeta');
  assert.equal($('#folder-use').disabled, false);

  // 4. Plain harness buttons: populated from catalog harnesses and launch raw via /api/agents/launch.
  const harnessBtns = $('#folder-quick-harnesses').children;
  assert.deepEqual(harnessBtns.map(b => b.dataset.fastHarness), ['codex', 'pi']);
  assert.equal($('#folder-quick-harnesses-group').hidden, false);
  await harnessBtns[1].onclick();
  assert.deepEqual(calls.at(-1), {url: '/api/agents/launch', method: 'POST', body: {cwd: '/home/me/zeta', harness: 'pi'}});
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr

    i18n_src = i18n.read_text()
    for key in ("'quick.launchHarness'", "'quick.recentFolders'"):
        assert key in i18n_src
