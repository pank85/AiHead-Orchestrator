"""Node harness for the Cockpit Crons and Tasks panes (app.js render + edit dialog)."""

import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"


def _slice(source: str, start: str, end: str) -> str:
    begin = source.index(start)
    return source[begin : source.index(end, begin) + len(end)]


def _extract_crons_js() -> str:
    source = APP.read_text(encoding="utf-8")
    helpers = "\n".join([
        _slice(source, "function action(fn) {", "\n"),
        _slice(source, "function fields(form) {", "\n"),
        _slice(source, "const nice=", "\n"),
        _slice(source, "function countBadge(selector,count) {", "\n"),
    ])
    panes = _slice(source, "const crons = {items: [], volatile: false, key: '', editingId: null};", "$('#tasks-refresh').onclick")
    return "\n".join([helpers, panes])


STUB = """
const assert = require('node:assert/strict');
function makeEl(tag = 'div') {
  const el = {
    tagName: tag.toUpperCase(), tag, className: '', textContent: '', title: '', value: '',
    checked: false, open: false, hidden: false, type: '', style: {}, dataset: {}, attrs: {},
    children: [], options: [], listeners: {}, elements: {}, firstChild: {textContent: ''},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    append(...nodes) {
      this.children.push(...nodes);
      for (const n of nodes) if (n?.nodeType === 3) this.textContent += n.textContent;
    },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); },
    showModal() { this.open = true; },
    close() { this.open = false; },
    reset() {},
    focus() {},
  };
  return el;
}
const dom = {};
const $ = sel => {
  if (dom[sel]) return dom[sel];
  const el = makeEl(sel === '#cron-form' ? 'form' : 'div');
  if (sel === '#cron-form') el.elements.kind = makeEl('select');
  return (dom[sel] = el);
};
const document = {
  createElement: tag => makeEl(tag),
  createTextNode: val => ({nodeType: 3, textContent: String(val)}),
};
class Option { constructor(label, value = label) { this.label = label; this.value = value; } }
class FormData {
  constructor(form) {
    for (const [key, el] of Object.entries(form.elements)) {
      if (el.type === 'checkbox') { if (el.checked) this.push([key, 'on']); }
      else this.push([key, el.value]);
    }
  }
  push(entry) { (this.entries ??= []).push(entry); }
  *[Symbol.iterator]() { yield* (this.entries || []); }
}
const text = (tag, value, className = '') => {
  const el = makeEl(tag);
  el.textContent = String(value ?? '');
  if (className) el.className = className;
  return el;
};
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;
const state = {terminals: [{address: 'tLive'}]};
const opened = [];
const openTerminal = id => opened.push(id);
const notices = [];
const notice = msg => notices.push(msg);
const calls = [];
let response = {};
const api = async (url, method = 'GET', body) => { calls.push({url, method, body}); return response; };
const addr = t => String(t.address ?? t.id ?? '');
"""

ASSERTIONS = """
// --- crons table -------------------------------------------------------------
response = {volatile: false, crons: [
  {id: 'c1', name: 'Nightly report', schedule: '0 2 * * *', kind: 'prompt', enabled: true, on: 'local',
   source: 'ai', harness: 'pi', effort: 'high', timeout_s: 1800, cwd: '/srv/app', prompt: 'do it',
   last_status: 'done', last_run_ms: Date.now() - 5000, run_count: 3},
  {id: 'c2', name: '', schedule: '0 * * * *', kind: 'command', enabled: false, on: 'box', source: 'user',
   line: './backup.sh', last_status: null, last_run_ms: null, run_count: 0},
]};
(async () => {
await refreshCrons();
assert.equal(dom['#crons-volatile'].hidden, true, 'volatile chip hidden when not volatile');
assert.equal(dom['#crons-badge'].hidden, true, 'no failed crons -> badge hidden');
const table = dom['#crons-list'].children[0];
assert.equal(table.className, 'cron-table');
const rows = table.children[1].children;
assert.equal(rows.length, 2);
const [r1, r2] = rows;
assert.equal(r1.dataset.id, 'c1');
const cells = r1.children;
assert.equal(cells.length, 8);
assert.equal(cells[0].children[0].checked, true);
assert.equal(cells[1].children[0].textContent, 'Nightly report');
assert.match(cells[1].children[1].textContent, /pi · high/);
assert.match(cells[1].children[1].textContent, /timeout 1800s/);
assert.equal(cells[2].children[0].textContent, '0 2 * * *');
assert.equal(cells[3].children[0].textContent, 'Prompt');
assert.match(cells[3].children[0].className, /kind-prompt/);
assert.equal(cells[4].children[0].textContent, 'local');
assert.equal(cells[5].children[0].textContent, 'AI');
assert.match(cells[5].children[0].className, /source-ai/);
assert.equal(cells[5].children[0].title, 'Created by an AiHead session');
assert.equal(cells[6].children[0].textContent, 'Done');
assert.equal(cells[6].children[0].className, 'status done');
assert.equal(cells[6].children[2].textContent, '3 runs');
// second row: disabled command cron, never run
const c2 = r2.children;
assert.equal(c2[0].children[0].checked, false);
assert.equal(c2[1].children[0].textContent, 'c2');
assert.equal(c2[3].children[0].textContent, 'Command');
assert.equal(c2[4].children[0].textContent, 'box');
assert.equal(c2[5].children[0].textContent, 'User');
assert.equal(c2[6].children[0].textContent, 'not run');
assert.equal(c2[6].children[0].className, 'status idle');

// --- edit dialog keeps the origin, create defaults to user --------------------
crons.editingId = 'c1';
const form = dom['#cron-form'];
Object.assign(form.elements, {
  name: {value: 'Nightly report'}, schedule: {value: '0 2 * * *'}, kind: {value: 'prompt'},
  prompt: {value: 'do it'}, on: {value: ''}, cwd: {value: ''}, harness: {value: ''}, model: {value: ''},
  effort: {value: ''}, timeout_s: {value: ''}, enabled: {type: 'checkbox', checked: true},
});
assert.equal(typeof form.onsubmit, 'function');
await form.onsubmit({preventDefault() {}, currentTarget: form});
assert.deepEqual(notices, ['Cron "Nightly report" saved.']);
const saved = calls.filter(c => c.method === 'PATCH').at(-1);
assert.equal(saved.url, '/api/crons/c1');
assert.equal(saved.body.source, 'ai', 'editing an AI cron keeps source=ai');
assert.equal(saved.body.kind, 'prompt');
assert.equal(saved.body.prompt, 'do it');
assert.equal('timeout_s' in saved.body, false, 'empty timeout is omitted');
assert.equal(calls.at(-1).url, '/api/crons', 'list is refreshed after saving');

crons.editingId = 'c2';
form.elements.kind.value = 'command';
form.elements.prompt.value = './backup.sh';
await form.onsubmit({preventDefault() {}, currentTarget: form});
assert.equal(calls.filter(c => c.method === 'PATCH').at(-1).body.source, 'user');
assert.equal(calls.filter(c => c.method === 'PATCH').at(-1).body.line, './backup.sh');

crons.editingId = null;
await form.onsubmit({preventDefault() {}, currentTarget: form});
const created = calls.filter(c => c.method === 'POST').at(-1);
assert.equal(created.url, '/api/crons');
assert.equal(created.body.source, 'user', 'create defaults to user');
assert.equal(notices.at(-1), 'Cron "Nightly report" created.');

// --- volatile chip honours the flag ------------------------------------------
response = {volatile: true, crons: []};
await refreshCrons();
assert.equal(dom['#crons-volatile'].hidden, false, 'volatile chip shown');
assert.match(dom['#crons-list'].children[0].textContent, /non-persistent mode/);
response = {volatile: false, crons: []};
await refreshCrons();
assert.equal(dom['#crons-volatile'].hidden, true);
assert.match(dom['#crons-list'].children[0].textContent, /No crons yet/);

// --- tasks table ---------------------------------------------------------------
response = {tasks: [
  {id: 'k1', objective: 'Nightly report', status: 'running', session_address: 'tLive', origin: 'cron',
   host: 'local', created_ms: Date.now() - 1000, updated_ms: Date.now() - 1000},
  {id: 'k2', objective: 'Old job', status: 'failed', session_address: 'tGone', origin: 'user',
   host: 'box', created_ms: Date.now() - 90000, updated_ms: Date.now() - 60000},
  {id: 'k3', objective: 'Weird', status: 'zombie', session_address: null, origin: 'robot',
   host: null, created_ms: 1, updated_ms: 1},
]};
await refreshTasks();
assert.equal(dom['#tasks-badge'].hidden, false);
assert.equal(dom['#tasks-badge'].textContent, '1');
const cards = dom['#tasks-list'].children[0];
assert.equal(cards.className, 'task-cards');
const trows = cards.children;
assert.equal(trows.length, 3);
const [t1, t2, t3] = trows;
assert.equal(t1.dataset.id, 'k1');
assert.equal(t1.children[0].children[0].className, 'status running');
assert.equal(t1.children[0].children[0].textContent, 'Running');
assert.equal(t1.children[0].children[1].children[0].textContent, 'Nightly report');
assert.match(t1.children[0].children[1].children[1].children[0].className, /origin-cron/);
assert.equal(t1.children[0].children[1].children[1].children[0].textContent, 'Cron');
assert.equal(t1.children[0].children[1].children[1].children[1].textContent, 'local');
assert.equal(t1.children[0].children[3].children[0].textContent, 'Open session');
t1.children[0].children[3].children[0].onclick();
await new Promise(r => setTimeout(r, 0));
assert.deepEqual(opened, ['tLive']);
assert.equal(t2.children[0].children[0].className, 'status failed');
assert.equal(t2.children[0].children[1].children[1].children[1].textContent, 'box');
assert.equal(t2.children[0].children[3].children[0].textContent, 'closed', 'finished session shows closed');
assert.equal(t3.children[0].children[0].className, 'status idle', 'unknown status falls back to idle');
assert.equal(t3.children[0].children[0].textContent, 'Zombie');
assert.equal(t3.children[0].children[1].children[1].children[1].textContent, 'local');
assert.equal(t3.children[0].children[3].children[0].textContent, '—');
// unchanged payload does not re-render
const before = dom['#tasks-list'].children[0];
await refreshTasks();
assert.equal(dom['#tasks-list'].children[0], before);
response = {tasks: []};
await refreshTasks();
assert.equal(dom['#tasks-badge'].hidden, true);
assert.match(dom['#tasks-list'].children[0].textContent, /No tasks recorded yet/);
assert.equal(notices.length, 3, 'no error notices');
console.log('crons+tasks pane harness ok');
})().catch(error => { console.error(error); process.exit(1); });
"""


def test_cockpit_crons_tasks_panes_render_and_edit():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit crons/tasks JavaScript")

    script = STUB + "\n" + _extract_crons_js() + "\n" + ASSERTIONS
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "crons+tasks pane harness ok" in proc.stdout


def test_cron_dialog_timeout_min_is_one():
    """The dialog's timeout input must not offer 0, which the backend rejects."""
    index = APP.with_name("index.html").read_text(encoding="utf-8")
    start = index.index('name="timeout_s"')
    tag = index[start : index.index(">", start)]
    assert 'min="1"' in tag and 'min="0"' not in tag


def test_hashchange_handles_crons_and_tasks_routes():
    source = APP.read_text(encoding="utf-8")
    handler = _slice(source, "window.addEventListener('hashchange'", "const CONN_STORAGE_KEY")
    assert "'crons'" in handler and "'tasks'" in handler
