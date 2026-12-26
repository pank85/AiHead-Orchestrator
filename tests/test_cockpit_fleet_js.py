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
const opened = [];
const openTerminal = id => opened.push(id);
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
    address: 'a1', name: 'Alpha Worker', machine: 'alpha-box',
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
assert.deepEqual(groups.map(g => g.dataset.host), ['local', 'alpha-box', 'zeta-box']);
assert.equal(groups.every(g => !g.className.includes('is-single-host')), true);
assert.equal(groups[0].className.includes('is-local'), true);
assert.equal(groups[1].className.includes('has-attention'), true);
assert.equal(groups[2].className.includes('has-attention'), false);

// Check counts, parent->child ordering, selection, and click behavior
assert.equal(groups[0].children[0].children[3].textContent, '2');
const localRows = groups[0].children[1].children;
assert.equal(localRows.length, 2);
assert.equal(localRows[0].title, 't-local-head');
assert.equal(localRows[0].className.includes('selected'), true);
assert.equal(localRows[1].title, 't-local-child');
assert.notEqual(localRows[1].style.paddingLeft, localRows[0].style.paddingLeft);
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
assert.equal($('#fleet-list').children[0].dataset.host, 'zeta-box');
assert.equal($('#fleet-list').children[0].open, true);

// Clearing search restores collapsed preference
$('#fleet-search').value = '';
renderFleet();
assert.equal($('#fleet-list').children[2].open, false);

// 3. Showing finished terminals renders Finished sub-group under its host
$('#show-finished').checked = true;
renderFleet();
const localGroupWithFin = $('#fleet-list').children[0];
assert.equal(localGroupWithFin.children[0].children[3].textContent, '3');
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
"""
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_cockpit_missing_skills_banner_lists_unique_skills():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise missing-skills banner JavaScript")

    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    fn_js = source[
        source.index("function renderTerminalSkillWarning(") : source.index(
            "let terminalSkillCheck;"
        )
    ]
    script = (
        """
const assert = require('node:assert/strict');
const dom = {
  '#terminal-skills-message': {textContent: ''},
  '#terminal-skills-warning': {hidden: true},
};
const $ = sel => dom[sel];
const state = {views: new Map()};
const requestAnimationFrame = fn => fn();
"""
        + fn_js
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
"""
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
