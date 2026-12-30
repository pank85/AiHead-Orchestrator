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


def _extract_launcher_js() -> str:
    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()

    session_name = source[
        source.index("function launcherSessionName(prefix, cwd) {") : source.index(
            "async function openLauncher("
        )
    ]
    load_folders = (
        "async function loadFolders("
        + source.split("async function loadFolders(", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    folder_browser = source[
        source.index("const folderDialog=$('#folder-dialog')") : source.index(
            "async function loadLauncherData()"
        )
    ]
    update = source[
        source.index("function updateLauncher() {") : source.index(
            "$('#spawn-form').elements.harness.onchange="
        )
    ]
    submit = (
        source[source.index("$('#spawn-form').onsubmit=async e=>{") :].split("\n};", 1)[
            0
        ]
        + "\n};\n"
    )
    return "\n".join(
        [_extract_path_basename_js(), session_name, load_folders, folder_browser, update, submit]
    )


def test_cockpit_launcher_js_cwd_sanitization_and_payloads():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit launcher JavaScript")

    launcher_js = _extract_launcher_js()
    script = (
        """
const assert = require('node:assert/strict');
const dom = {};
const $ = key => dom[key] ??= {};
const action = fn => fn;
const form = $('#spawn-form');
form.elements = Object.fromEntries(
  [
    'terminal_type', 'skill', 'cwd', 'name', 'harness', 'effort',
    'model_select', 'model_custom', 'intent', 'automode',
    'use_merge_requests', 'allow_standalone', 'argv', 'keep',
  ].map(key => [key, {value: '', disabled: false, checked: false}])
);
form.elements.cwd.listeners = {};
form.elements.cwd.addEventListener = function(type, fn) {
  (this.listeners[type] ??= []).push(fn);
};
form.elements.cwd.dispatchEvent = function(event) {
  if (event.type === 'input' && typeof this.oninput === 'function') this.oninput(event);
  for (const fn of this.listeners[event.type] || []) fn(event);
};

$('#folder-dialog').open = false;
$('#folder-dialog').showModal = function() { this.open = true; };
$('#folder-dialog').close = function() { this.open = false; };
$('#folder-dialog').addEventListener = () => {};
$('#folder-entries').children = [];
$('#folder-entries').contains = () => false;
$('#folder-entries').replaceChildren = function() { this.children = []; };
$('#folder-entries').append = function(el) { this.children.push(el); };
$('#folder-roots').focus = () => {};
$('#folder-chips').replaceChildren = () => {};
$('#folder-chips').append = () => {};
$('#folder-options').replaceChildren = () => {};
$('#folder-options').append = () => {};
$('#spawn-dialog').close = () => {};
$('#spawn-submit').disabled = false;
$('#spawn-submit').textContent = 'Launch';

const document = {
  activeElement: null,
  createElement: tag => ({tag, type: '', textContent: '', onclick: null, append() {}}),
};
const Option = class { constructor(label, value) { this.label = label; this.value = value; } };
const text = (tag, content, className = '') => ({tag, textContent: content, className});
const state = {skills: [], models: {}, aihead: {}, harnesses: {}};
const setSpawnError = message => { if (message) throw Error(message); };
const updateLauncherEffort = () => {};
const updateLauncherModels = () => {};
const suggestSessionName = () => {};
const notice = () => {};
const refreshFleet = async () => {};
const openTerminal = () => {};

let foldersData = {
  default_folder: '', shell_default_folder: '', favorites: [], recent: [],
};
let browseResponse = {
  path: '/host/projects/demo',
  parent: '/host/projects',
  directories: [],
  truncated: false,
};
const apiCalls = [];
const api = async (path, method = 'GET', data = undefined) => {
  apiCalls.push({path, method, data});
  if (path === '/api/folders') return foldersData;
  if (path.startsWith('/api/folders/browse')) return browseResponse;
  return {address: 'term-1'};
};
"""
        + launcher_js
        + """
async function run() {
  // 1. launcherSessionName trims whitespace and trailing slashes (POSIX and Windows)
  assert.equal(launcherSessionName('agent', '  /host/repo/  '), 'agent-repo');
  assert.equal(launcherSessionName('shell', '  ~/workspace/app/// '), 'shell-app');
  assert.equal(launcherSessionName('agent', '  C:\\\\Users\\\\dev\\\\proj\\\\  '), 'agent-proj');
  assert.equal(launcherSessionName('shell', 'C:\\\\Users\\\\dev\\\\app'), 'shell-app');
  assert.equal(launcherSessionName('agent', '   '), 'agent');
  assert.equal(launcherSessionName('shell', ''), 'shell');
  assert.equal(launcherSessionName('shell', null), 'shell');

  // 2. loadFolders with empty Docker default_folder keeps cwd empty across type switches
  await loadFolders();
  assert.equal(form.elements.cwd.value, '');
  form.elements.terminal_type.value = 'agent';
  form.elements.terminal_type.onchange();
  assert.equal(form.elements.cwd.value, '');
  form.elements.terminal_type.value = 'shell';
  form.elements.terminal_type.onchange();
  assert.equal(form.elements.cwd.value, '');

  // 3. #folder-browse trims cwd.value before querying, and folderUse.onclick sets browsed path
  foldersData = {
    default_folder: '/host/default', shell_default_folder: '/host/shell', favorites: [], recent: [],
  };
  await loadFolders();
  form.elements.cwd.value = '   ';
  $('#folder-browse').onclick();
  await Promise.resolve();
  assert.equal(apiCalls.at(-1).path, '/api/folders/browse?');

  form.elements.cwd.value = '  /host/projects/demo  ';
  $('#folder-browse').onclick();
  await Promise.resolve();
  assert.equal(apiCalls.at(-1).path, '/api/folders/browse?path=%2Fhost%2Fprojects%2Fdemo');

  folderUse.onclick();
  assert.equal(form.elements.cwd.value, '/host/projects/demo');
  assert.equal($('#folder-dialog').open, false);

  // Switching terminal_type after folderUse.onclick must preserve the browsed folder
  form.elements.terminal_type.value = 'shell';
  form.elements.terminal_type.onchange();
  assert.equal(form.elements.cwd.value, '/host/projects/demo');

  // 4. onsubmit payloads for shell, agent (no skill), agent (aihead), agent (ergo)
  async function submitForm(type, skill, cwdValue) {
    form.elements.terminal_type.disabled = false;
    form.elements.terminal_type.value = type;
    form.elements.skill.value = skill;
    form.elements.cwd.value = cwdValue;
    form.elements.name.value = '';
    form.elements.intent.value = skill && skill !== 'aihead' ? 'Run task' : '';
    updateLauncher();
    await form.onsubmit({currentTarget: form, preventDefault() {}});
    return apiCalls.at(-1);
  }

  // Shell branch
  let call = await submitForm('shell', '', '  /host/shell-dir  ');
  assert.equal(call.path, '/api/terminals');
  assert.equal(call.data.cwd, '/host/shell-dir');
  assert.equal(call.data.name, 'shell-shell-dir');

  call = await submitForm('shell', '', '   \\t ');
  assert.equal(call.path, '/api/terminals');
  assert.equal(Object.hasOwn(call.data, 'cwd'), false);
  assert.equal(call.data.name, 'shell');

  call = await submitForm('shell', '', '  ~/projects/foo  ');
  assert.equal(call.path, '/api/terminals');
  assert.equal(call.data.cwd, '~/projects/foo');
  assert.equal(call.data.name, 'shell-foo');

  // Agent (no skill -> /api/agents/launch)
  call = await submitForm('agent', '', '  /host/agent-dir  ');
  assert.equal(call.path, '/api/agents/launch');
  assert.equal(call.data.cwd, '/host/agent-dir');

  call = await submitForm('agent', '', '   ');
  assert.equal(call.path, '/api/agents/launch');
  assert.equal(Object.hasOwn(call.data, 'cwd'), false);

  call = await submitForm('agent', '', '  ~/dev/bar  ');
  assert.equal(call.path, '/api/agents/launch');
  assert.equal(call.data.cwd, '~/dev/bar');

  call = await submitForm('agent', '', '/host/projects/demo');
  assert.equal(call.path, '/api/agents/launch');
  assert.equal(call.data.cwd, '/host/projects/demo');

  // Agent (aihead -> /api/aihead/ensure)
  call = await submitForm('agent', 'aihead', '  /host/aihead-dir  ');
  assert.equal(call.path, '/api/aihead/ensure');
  assert.equal(call.data.cwd, '/host/aihead-dir');

  call = await submitForm('agent', 'aihead', '   ');
  assert.equal(call.path, '/api/aihead/ensure');
  assert.equal(Object.hasOwn(call.data, 'cwd'), false);

  call = await submitForm('agent', 'aihead', ' ~/aihead-proj ');
  assert.equal(call.path, '/api/aihead/ensure');
  assert.equal(call.data.cwd, '~/aihead-proj');

  // Agent (ergo -> /api/workflows/launch)
  call = await submitForm('agent', 'ergo', '  /host/ergo-dir  ');
  assert.equal(call.path, '/api/workflows/launch');
  assert.equal(call.data.cwd, '/host/ergo-dir');

  call = await submitForm('agent', 'ergo', '   ');
  assert.equal(call.path, '/api/workflows/launch');
  assert.equal(Object.hasOwn(call.data, 'cwd'), false);

  call = await submitForm('agent', 'ergo', ' ~/ergo-proj ');
  assert.equal(call.path, '/api/workflows/launch');
  assert.equal(call.data.cwd, '~/ergo-proj');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )

    timeout = 60
    try:
        result = subprocess.run(
            [node, "-e", script], text=True, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"Node.js did not finish the Cockpit launcher JS checks within {timeout}s",
            pytrace=False,
        )
    assert result.returncode == 0, result.stderr


def _extract_run_config_js() -> str:
    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    session_name = source[
        source.index("function launcherSessionName(prefix, cwd) {") : source.index(
            "async function openLauncher("
        )
    ]
    launcher_core = source[
        source.index("function effectiveLauncherHarness(form, skill) {") : source.index(
            "async function templates()"
        )
    ]
    return "\n".join([_extract_path_basename_js(), session_name, launcher_core])


def test_cockpit_per_run_aihead_config_ui_and_payload():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit launcher JavaScript")

    launcher_js = _extract_run_config_js()
    script = (
        """
const assert = require('node:assert/strict');

function makeElement(tag = 'div') {
  const el = {
    tagName: tag.toUpperCase(),
    tag,
    type: '',
    value: '',
    checked: false,
    disabled: false,
    hidden: false,
    required: false,
    tabIndex: 0,
    className: '',
    textContent: '',
    placeholder: '',
    dataset: {},
    attrs: {},
    children: [],
    options: [],
    listeners: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    focus() { el._focused = true; },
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
    dispatchEvent(event) {
      const handler = this['on' + event.type];
      if (typeof handler === 'function') handler(event);
      for (const fn of this.listeners[event.type] || []) fn(event);
    },
    click() {
      if (this.type === 'checkbox' && !this.disabled) {
        this.checked = !this.checked;
        this.dispatchEvent({type: 'change', target: this});
      }
      if (typeof this.onclick === 'function') this.onclick({target: this, currentTarget: this});
      for (const fn of this.listeners.click || []) fn({target: this, currentTarget: this});
    },
  };
  return el;
}

const dom = {};
const $ = key => {
  if (!dom[key]) {
    const tag = (
      key.includes('harness') || key.includes('model') || key.includes('effort')
        ? 'select'
        : 'div'
    );
    dom[key] = makeElement(tag);
  }
  return dom[key];
};
for (const sel of [
  '#spawn-tabs', '#spawn-panel-launch', '#spawn-panel-run-config',
  '#spawn-run-config-badge', '#run-config-skills', '#run-config-harnesses',
  '#run-config-models', '#run-config-skills-hint', '#run-config-harnesses-hint',
  '#spawn-model-custom-wrap', '#rc-host-model-custom-wrap',
  '#spawn-defaults', '#spawn-intent-label', '#spawn-effort-hint',
  '#spawn-type-field', '#spawn-folder', '#spawn-name', '#spawn-command',
  '#spawn-agent', '#spawn-skill', '#spawn-automode', '#spawn-merge-requests',
  '#spawn-standalone', '#spawn-error',
]) $(sel);
for (const btn of [
  '#spawn-tab-launch', '#spawn-tab-run-config', '#spawn-run-config-reset', '#spawn-submit',
]) {
  dom[btn] = makeElement('button');
}
dom['#spawn-submit'].textContent = 'Launch';
dom['#spawn-dialog'] = makeElement('dialog');
dom['#spawn-dialog'].close = () => { dom['#spawn-dialog'].open = false; };
dom['#rc-host-harness'] = makeElement('select');
dom['#rc-host-model'] = makeElement('select');
dom['#rc-host-effort'] = makeElement('select');
dom['#rc-host-model-custom'] = makeElement('input');

const form = $('#spawn-form');
form.elements = {
  terminal_type: makeElement('select'),
  skill: makeElement('select'),
  cwd: makeElement('input'),
  name: makeElement('input'),
  harness: makeElement('select'),
  effort: makeElement('select'),
  model_select: makeElement('select'),
  model_custom: makeElement('input'),
  intent: makeElement('textarea'),
  automode: makeElement('input'),
  use_merge_requests: makeElement('input'),
  allow_standalone: makeElement('input'),
  argv: makeElement('textarea'),
  keep: makeElement('input'),
};
for (const el of Object.values(form.elements)) el.form = form;
form.elements.use_merge_requests.checked = true;

const document = {
  activeElement: null,
  createElement: tag => makeElement(tag),
  createTextNode: value => ({nodeType: 3, textContent: String(value)}),
};
class Option {
  constructor(label, value = label) {
    this.label = label;
    this.textContent = label;
    this.value = value;
  }
}
const text = (tag, value, className = '') => {
  const el = makeElement(tag);
  el.textContent = String(value ?? '');
  if (className) el.className = className;
  return el;
};
const state = {
  skills: [{name: 'aihead', default_binding: {harness: 'claude', model: 'sonnet', effort: 'high'}}],
  harnesses: {
    claude: {effort_flag: '--effort'},
    codex: {effort_flag: '--effort'},
    gemini: {effort_flag: ''},
  },
  models: {
    claude: ['sonnet', 'opus'],
    codex: ['gpt-5.4'],
  },
  aihead: {
    available_skills: ['ergo', 'orchestration', 'council', 'direct'],
    disabled_harnesses: ['gemini'],
    available_models: {core: {claude: ['sonnet', 'opus']}},
    known_harness_models: {
      claude: ['sonnet', 'opus', 'haiku'],
      codex: ['gpt-5.4', 'o3'],
      gemini: ['gemini-2.5-pro'],
    },
    binding: {kind: 'claude', model: 'sonnet', effort: 'high'},
  },
};
const setSpawnError = message => {
  dom['#spawn-error'].textContent = message;
  dom['#spawn-error'].hidden = !message;
};
const suggestSessionName = () => {};
const notice = () => {};
const refreshFleet = async () => {};
const openTerminal = () => {};
const apiCalls = [];
const api = async (path, method = 'GET', data = undefined) => {
  apiCalls.push({path, method, data});
  return {address: 'term-aihead'};
};
"""
        + launcher_js
        + """
async function run() {
  // 1. Non-aihead modes hide #spawn-tabs
  form.elements.terminal_type.value = 'shell';
  form.elements.skill.value = '';
  updateLauncher();
  assert.equal($('#spawn-tabs').hidden, true);
  assert.equal($('#spawn-panel-run-config').hidden, true);

  form.elements.terminal_type.value = 'agent';
  form.elements.skill.value = 'ergo';
  updateLauncher();
  assert.equal($('#spawn-tabs').hidden, true);
  assert.deepEqual(
    form.elements.harness.options.map(o => o.value),
    ['', 'claude', 'codex', 'gemini'],
  );

  // 2. AiHead mode shows #spawn-tabs and omits run_config when unmodified
  form.elements.skill.value = 'aihead';
  updateLauncher();
  assert.equal($('#spawn-tabs').hidden, false);
  assert.equal($('#spawn-tab-launch').getAttribute('aria-selected'), 'true');
  assert.equal($('#spawn-tab-run-config').getAttribute('aria-selected'), 'false');
  assert.equal($('#spawn-run-config-badge').hidden, true);
  assert.equal($('#spawn-run-config-reset').hidden, true);
  assert.deepEqual(form.elements.harness.options.map(o => o.value), ['', 'claude', 'codex']);
  assert.deepEqual(
    form.elements.model_select.options.map(o => o.value),
    ['', 'sonnet', 'opus', '__custom__'],
  );

  await form.onsubmit({currentTarget: form, preventDefault() {}});
  assert.equal(apiCalls.at(-1).path, '/api/aihead/ensure');
  assert.equal(Object.hasOwn(apiCalls.at(-1).data, 'run_config'), false);

  // 3. Tab switching via click and keyboard arrows
  $('#spawn-tab-run-config').click();
  assert.equal($('#spawn-panel-launch').hidden, true);
  assert.equal($('#spawn-panel-run-config').hidden, false);
  assert.equal($('#spawn-tab-run-config').getAttribute('aria-selected'), 'true');

  $('#spawn-tabs').dispatchEvent({type: 'keydown', key: 'ArrowLeft', preventDefault() {}});
  assert.equal($('#spawn-panel-launch').hidden, false);
  assert.equal($('#spawn-panel-run-config').hidden, true);
  assert.equal($('#spawn-tab-launch')._focused, true);

  $('#spawn-tabs').dispatchEvent({type: 'keydown', key: 'ArrowRight', preventDefault() {}});
  assert.equal($('#spawn-panel-run-config').hidden, false);

  // 4. Skills toggles & last-skill guard
  const skillBoxes = $('#run-config-skills').children.map(lbl => lbl.children[0]);
  assert.equal(skillBoxes.length, 4);
  assert.equal(skillBoxes.every(cb => cb.checked), true);
  // Uncheck all except 'ergo'
  for (let i = 1; i < skillBoxes.length; i++) skillBoxes[i].click();
  assert.equal($('#spawn-run-config-badge').hidden, false);
  assert.equal($('#spawn-run-config-reset').hidden, false);
  // Attempt to uncheck last skill ('ergo')
  skillBoxes[0].click();
  assert.equal(skillBoxes[0].checked, true);
  assert.equal($('#run-config-skills-hint').hidden, false);

  // 5. Harnesses toggles (enable gemini, disable codex, guard last harness)
  const harnessBoxes = $('#run-config-harnesses').children.map(lbl => lbl.children[0]);
  assert.deepEqual(harnessBoxes.map(cb => cb.checked), [true, true, false]);
  harnessBoxes[2].click(); // enable gemini
  harnessBoxes[1].click(); // disable codex
  assert.deepEqual(form.elements.harness.options.map(o => o.value), ['', 'claude', 'gemini']);
  assert.deepEqual($('#rc-host-harness').options.map(o => o.value), ['', 'claude', 'gemini']);
  assert.deepEqual(
    $('#run-config-models').children.map(c => c.dataset.harness),
    ['claude', 'gemini'],
  );

  // Enable codex back, disable claude and gemini -> last harness guard
  harnessBoxes[1].click(); // codex on
  harnessBoxes[0].click(); // claude off
  assert.equal(form.elements.harness.value, ''); // claude was selected -> reset to Default
  harnessBoxes[2].click(); // gemini off -> only codex left
  harnessBoxes[1].click(); // attempt to turn off codex
  assert.equal(harnessBoxes[1].checked, true);
  assert.equal($('#run-config-harnesses-hint').hidden, false);
  // Turn claude and gemini back on for model & harness-override tests
  harnessBoxes[0].click();
  harnessBoxes[2].click();

  // 6. Bidirectional sync between #rc-host-* and launch tab selects
  $('#rc-host-harness').value = 'claude';
  $('#rc-host-harness').dispatchEvent({type: 'change', target: $('#rc-host-harness')});
  assert.equal(form.elements.harness.value, 'claude');

  // 7. Per-harness model checklist & custom model addition
  const claudeCard = $('#run-config-models').children.find(c => c.dataset.harness === 'claude');
  const claudeModelBoxes = claudeCard.children[1].children.map(lbl => lbl.children[0]);
  // Uncheck 'opus'
  claudeModelBoxes[1].click();
  assert.deepEqual(
    form.elements.model_select.options.map(o => o.value),
    ['', 'sonnet', '__custom__'],
  );
  // Add custom model
  const customRow = claudeCard.children[2];
  customRow.children[0].value = 'claude-custom-4';
  customRow.children[1].click();
  assert.deepEqual(
    form.elements.model_select.options.map(o => o.value),
    ['', 'sonnet', 'claude-custom-4', '__custom__'],
  );

  // Select model via #rc-host-model and effort via #rc-host-effort
  $('#rc-host-model').value = 'claude-custom-4';
  $('#rc-host-model').dispatchEvent({type: 'change', target: $('#rc-host-model')});
  assert.equal(form.elements.model_select.value, 'claude-custom-4');
  $('#rc-host-effort').value = 'medium';
  $('#rc-host-effort').dispatchEvent({type: 'change', target: $('#rc-host-effort')});
  assert.equal(form.elements.effort.value, 'medium');

  await form.onsubmit({currentTarget: form, preventDefault() {}});
  const ensureData = apiCalls.at(-1).data;
  assert.equal(ensureData.kind, 'claude');
  assert.equal(ensureData.model, 'claude-custom-4');
  assert.equal(ensureData.effort, 'medium');
  assert.deepEqual(ensureData.run_config, {
    skills: ['ergo'],
    harnesses: {claude: true, codex: true, gemini: true},
    models: {claude: ['sonnet', 'claude-custom-4']},
  });

  // 8. Reset defaults restores clean state and omits run_config
  $('#spawn-run-config-reset').click();
  assert.equal($('#spawn-run-config-badge').hidden, true);
  assert.equal($('#spawn-run-config-reset').hidden, true);
  await form.onsubmit({currentTarget: form, preventDefault() {}});
  assert.equal(Object.hasOwn(apiCalls.at(-1).data, 'run_config'), false);
}
run().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )

    timeout = 60
    try:
        result = subprocess.run(
            [node, "-e", script], text=True, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"Node.js did not finish the per-run config JS checks within {timeout}s",
            pytrace=False,
        )
    assert result.returncode == 0, result.stderr


def _extract_tab_management_js() -> str:
    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    addr_label = source[
        source.index("const addr = t =>") : source.index("const HARNESS_ICONS = {")
    ]
    status_finished = source[
        source.index("const status = t =>") : source.index("const text = ")
    ]
    tab_mgmt = source[
        source.index("function paneOf(address) {") : source.index(
            "async function terminalAction("
        )
    ]
    return "\n".join([_extract_path_basename_js(), addr_label, status_finished, tab_mgmt])


def test_cockpit_tab_reconcile_and_close_idle_tabs():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit tab management JavaScript")

    tab_js = _extract_tab_management_js()
    script = (
        """
const assert = require('node:assert/strict');

function makeElement(tag = 'div') {
  const el = {
    tagName: tag.toUpperCase(),
    tag,
    type: '',
    value: '',
    disabled: false,
    hidden: false,
    className: '',
    textContent: '',
    title: '',
    dataset: {},
    attrs: {},
    children: [],
    classList: {
      set: new Set(),
      add(c) { this.set.add(c); },
      remove(c) { this.set.delete(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (this.set.has(c)) this.set.delete(c); else this.set.add(c);
        } else if (force) this.set.add(c);
        else this.set.delete(c);
      },
      contains(c) { return this.set.has(c); },
    },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener() {},
  };
  return el;
}

const dom = {};
const $ = key => dom[key] ??= makeElement('div');
const $$ = () => [];
for (const id of [
  '#terminal-tabs', '#terminal-panes', '#terminal-controls',
  '#layout-toggle', '#remove', '#keep', '#close-idle-tabs',
]) {
  dom[id] = makeElement('button');
}
dom['#close-idle-tabs'].disabled = true;
dom['#close-idle-tabs'].setAttribute('aria-label', 'Close idle tabs (none idle)');

const document = {
  createElement: tag => makeElement(tag),
};
const requestAnimationFrame = () => {};
const fontSize = 14;
class TerminalPane {
  constructor(pane, address) {
    this.pane = pane;
    this.address = address;
    this.destroyed = false;
  }
  resize() {}
  destroy() { this.destroyed = true; }
}
const text = (tag, value, className = '') => {
  const el = makeElement(tag);
  el.textContent = String(value ?? '');
  if (className) el.className = className;
  return el;
};
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;

const state = {
  terminals: [],
  selected: null,
  open: [],
  openedFinished: new Set(),
  split: false,
  panes: {left: [], right: []},
  active: {left: null, right: null},
  activePane: 'left',
  views: new Map(),
};

let fleetRenders = 0;
const renderFleet = () => { fleetRenders += 1; };
const switchView = () => {};
const notices = [];
const notice = msg => { notices.push(msg); };
"""
        + tab_js
        + """
// --- Part 1: reconcileOpenTabs() ---
state.terminals = [
  {address: 't1', name: 'worker-1', status: {state: 'working'}},
  {address: 't2', name: 'worker-2', status: {state: 'working'}},
  {address: 't3', name: 'worker-3', status: {state: 'working'}},
  {address: 't4', name: 'old-finished', state: 'finished', exit_code: 0},
];
openTerminal('t1');
openTerminal('t2');
openTerminal('t3');
openTerminal('t4');
assert.deepEqual(state.open, ['t1', 't2', 't3', 't4']);
assert.equal(state.openedFinished.has('t4'), true);
assert.equal(state.openedFinished.has('t1'), false);

// t2 finishes naturally, t3 disappears, t4 stays finished (explicitly opened)
state.terminals = [
  {address: 't1', name: 'worker-1', status: {state: 'working'}},
  {address: 't2', name: 'worker-2', state: 'finished', exit_code: 0},
  {address: 't4', name: 'old-finished', state: 'finished', exit_code: 0},
];
notices.length = 0;
reconcileOpenTabs();
assert.deepEqual(state.open, ['t1', 't4']);
assert.equal(state.openedFinished.has('t4'), true);
assert.equal(notices.at(-1), 'Closed 2 finished tabs');

// Single finished tab closure announces its label
state.terminals = [
  {address: 't1', name: 'worker-1', state: 'finished', exit_code: 0},
  {address: 't4', name: 'old-finished', state: 'finished', exit_code: 0},
];
notices.length = 0;
reconcileOpenTabs();
assert.deepEqual(state.open, ['t4']);
assert.equal(notices.at(-1), 'Closed finished tab: worker-1');

// Disappeared tab is closed even if it was explicitly opened while finished
state.terminals = [];
notices.length = 0;
reconcileOpenTabs();
assert.deepEqual(state.open, []);
assert.equal(state.openedFinished.has('t4'), false);
assert.equal(notices.at(-1), 'Closed finished tab: t4');

// --- Part 2: isIdleTab() and #close-idle-tabs ---
state.terminals = [
  {address: 'active', name: 'active-idle', status: {state: 'idle'}},
  {address: 'bg-idle', name: 'bg-idle', status: {state: 'idle'}},
  {address: 'bg-done', name: 'bg-done', status: {state: 'done'}},
  {address: 'bg-head', name: 'aihead', status: {state: 'idle'}, labels: {'aihead.role': 'head'}},
  {address: 'bg-working', name: 'working', status: {state: 'working'}},
  {address: 'bg-blocked', name: 'blocked', status: {state: 'blocked'}},
  {address: 'bg-fin', name: 'finished', state: 'finished', exit_code: 0},
];
for (const t of state.terminals) openTerminal(t.address);
// Make 'active' the selected tab
openTerminal('active');
assert.equal(state.selected, 'active');

assert.equal(isIdleTab('active'), false);
assert.equal(isIdleTab('bg-idle'), true);
assert.equal(isIdleTab('bg-done'), true);
assert.equal(isIdleTab('bg-head'), false);
assert.equal(isIdleTab('bg-working'), false);
assert.equal(isIdleTab('bg-blocked'), false);
assert.equal(isIdleTab('bg-fin'), false);
assert.equal($('#close-idle-tabs').disabled, false);
assert.equal($('#close-idle-tabs').getAttribute('aria-label'), 'Close 2 idle tabs');

// Split mode protects both active.left and active.right
state.split = true;
moveTab('bg-done', 'right');
state.selected = 'active';
state.activePane = 'left';
state.active.left = 'active';
state.active.right = 'bg-done';
renderTerminals();
assert.equal(isIdleTab('active'), false);
assert.equal(isIdleTab('bg-done'), false);
assert.equal(isIdleTab('bg-idle'), true);
assert.equal($('#close-idle-tabs').disabled, false);
assert.equal($('#close-idle-tabs').getAttribute('aria-label'), 'Close 1 idle tab');

// Return to focus mode and click #close-idle-tabs
state.split = false;
state.selected = 'active';
renderTerminals();
notices.length = 0;
$('#close-idle-tabs').onclick();
assert.deepEqual(state.open, ['active', 'bg-head', 'bg-working', 'bg-blocked', 'bg-fin']);
assert.equal($('#close-idle-tabs').disabled, true);
assert.equal($('#close-idle-tabs').getAttribute('aria-label'), 'Close idle tabs (none idle)');
assert.equal(notices.at(-1), 'Closed 2 idle tabs (sessions still running in fleet)');
"""
    )

    timeout = 60
    try:
        result = subprocess.run(
            [node, "-e", script], text=True, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"Node.js did not finish the Cockpit tab management JS checks within {timeout}s",
            pytrace=False,
        )
    assert result.returncode == 0, result.stderr


def test_cockpit_refresh_fleet_preserves_terminal_pane_and_focus():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit focus preservation JavaScript")

    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    refresh_fleet = source[
        source.index("async function refreshFleet() {") : source.index(
            "$('#fleet-search').addEventListener"
        )
    ]
    tab_js = _extract_tab_management_js()
    script = (
        """
const assert = require('node:assert/strict');

const document = {
  body: null,
  activeElement: null,
  createElement: tag => makeElement(tag),
};

function makeElement(tag = 'div') {
  const el = {
    tagName: tag.toUpperCase(),
    tag,
    type: '',
    value: '',
    checked: false,
    disabled: false,
    hidden: false,
    className: '',
    textContent: '',
    title: '',
    parentNode: null,
    dataset: {},
    attrs: {},
    children: [],
    replaceChildrenCalls: 0,
    classList: {
      set: new Set(),
      add(c) { this.set.add(c); },
      remove(c) { this.set.delete(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (this.set.has(c)) this.set.delete(c); else this.set.add(c);
        } else if (force) this.set.add(c);
        else this.set.delete(c);
      },
      contains(c) { return this.set.has(c); },
    },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    contains(target) {
      let cur = target;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    },
    focus() { document.activeElement = this; },
    append(...nodes) {
      for (const node of nodes) {
        if (node && typeof node === 'object') {
          if (node.parentNode && node.parentNode !== this) {
            const idx = node.parentNode.children.indexOf(node);
            if (idx !== -1) node.parentNode.children.splice(idx, 1);
            if (node.contains && node.contains(document.activeElement)) {
              document.activeElement = document.body;
            }
          }
          node.parentNode = this;
        }
        this.children.push(node);
      }
    },
    replaceChildren(...nodes) {
      this.replaceChildrenCalls += 1;
      for (const child of this.children) {
        if (child && typeof child === 'object') {
          if (child.contains && child.contains(document.activeElement)) {
            document.activeElement = document.body;
          }
          child.parentNode = null;
        }
      }
      this.children = [];
      this.append(...nodes);
    },
    addEventListener() {},
  };
  return el;
}

document.body = makeElement('body');
document.activeElement = document.body;

const dom = {};
const $ = key => dom[key] ??= makeElement('div');
const $$ = () => [];
for (const id of [
  '#terminal-tabs', '#terminal-panes', '#terminal-controls',
  '#layout-toggle', '#remove', '#keep', '#close-idle-tabs',
  '#show-finished', '#hidden-count',
]) {
  dom[id] = makeElement('div');
}

const requestAnimationFrame = () => {};
const fontSize = 14;
class TerminalPane {
  constructor(pane, address) {
    this.pane = pane;
    this.address = address;
    this.destroyed = false;
    this.textarea = makeElement('textarea');
    this.textarea.className = 'xterm-helper-textarea';
    pane.append(this.textarea);
    this.term = {
      focusCalls: 0,
      focus: () => {
        this.term.focusCalls += 1;
        this.textarea.focus();
      },
    };
  }
  resize() {}
  destroy() { this.destroyed = true; }
}
const text = (tag, value, className = '') => {
  const el = makeElement(tag);
  el.textContent = String(value ?? '');
  if (className) el.className = className;
  return el;
};
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;

const state = {
  terminals: [],
  selected: null,
  open: [],
  openedFinished: new Set(),
  split: false,
  panes: {left: [], right: []},
  active: {left: null, right: null},
  activePane: 'left',
  views: new Map(),
};

let fleetTerminalsResponse = [];
const api = async () => ({terminals: fleetTerminalsResponse, hidden_finished: 0});
const renderFleet = () => {};
const switchView = () => {};
const notice = () => {};
"""
        + tab_js
        + "\n"
        + refresh_fleet
        + """
async function run() {
  // 1. Focus mode: background refreshFleet() must NOT detach #terminal-panes or blur xterm
  fleetTerminalsResponse = [
    {address: 't1', name: 'worker-1', status: {state: 'working'}, keep: false},
    {address: 't2', name: 'worker-2', status: {state: 'working'}, keep: false},
  ];
  await refreshFleet();
  openTerminal('t2');
  openTerminal('t1');
  const panes = $('#terminal-panes');
  const mountedPane = state.views.get('t1').pane;
  const xtermTextarea = state.views.get('t1').textarea;
  xtermTextarea.focus();
  assert.equal(document.activeElement, xtermTextarea);

  const callsBefore = panes.replaceChildrenCalls;

  // Simulate background fleet poll / WS event with status, keep, and label updates
  fleetTerminalsResponse = [
    {address: 't1', name: 'worker-1-renamed', status: {state: 'working'}, keep: true},
    {address: 't2', name: 'worker-2', status: {state: 'idle'}, keep: false},
  ];
  await refreshFleet();
  await refreshFleet();

  assert.equal(panes.replaceChildrenCalls, callsBefore);
  assert.equal(panes.children[0], mountedPane);
  assert.equal(document.activeElement, xtermTextarea);
  assert.equal(state.views.get('t1').term.focusCalls, 0);
  assert.equal($('#keep').textContent, 'Unkeep');
  assert.equal($('#close-idle-tabs').disabled, false);
  assert.equal(state.views.get('t1').nameEl.textContent, 'worker-1-renamed');

  // 2. Focus inside #terminal-tabs is preserved across background refreshFleet()
  const t1TabBtn = $('#terminal-tabs').children.find(b => b.dataset.address === 't1');
  t1TabBtn.focus();
  assert.equal(document.activeElement, t1TabBtn);
  await refreshFleet();
  assert.equal(document.activeElement.dataset.address, 't1');
  assert.equal($('#terminal-tabs').contains(document.activeElement), true);

  // 3. Split mode: background refreshFleet() preserves both panes and xterm focus
  state.split = true;
  moveTab('t2', 'right');
  state.selected = 't1';
  state.activePane = 'left';
  renderTerminals();
  const splitLeftPane = state.views.get('t1').pane;
  const splitTextarea = state.views.get('t1').textarea;
  splitTextarea.focus();
  const splitCallsBefore = panes.replaceChildrenCalls;

  await refreshFleet();
  assert.equal(panes.replaceChildrenCalls, splitCallsBefore);
  assert.equal(state.views.get('t1').pane, splitLeftPane);
  assert.equal(document.activeElement, splitTextarea);

  // 4. Split mode: when the other pane finishes, layout rebuilds and restores active focus
  fleetTerminalsResponse = [
    {address: 't1', name: 'worker-1-renamed', status: {state: 'working'}, keep: true},
    {address: 't2', name: 'worker-2', state: 'finished', exit_code: 0},
  ];
  await refreshFleet();
  assert.equal(panes.replaceChildrenCalls, splitCallsBefore + 1);
  assert.equal(document.activeElement, splitTextarea);
  assert.equal(state.views.get('t1').term.focusCalls, 1);

  // 5. Rebuilding a pane must not steal focus from an input the user is typing in.
  state.split = false;
  state.selected = 't1';
  renderedPanesLayout = 'stale';
  const composer = makeElement('input');
  const origReplace = panes.replaceChildren.bind(panes);
  panes.replaceChildren = function(...nodes) {
    origReplace(...nodes);
    if (document.activeElement === document.body) composer.focus();
  };
  state.views.get('t1').textarea.focus();
  const focusCallsBeforeSteal = state.views.get('t1').term.focusCalls;
  renderTerminals();
  assert.equal(document.activeElement, composer);
  assert.equal(state.views.get('t1').term.focusCalls, focusCallsBeforeSteal);
  panes.replaceChildren = origReplace;
}
run().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )

    timeout = 60
    try:
        result = subprocess.run(
            [node, "-e", script], text=True, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"Node.js did not finish the Cockpit focus preservation checks within {timeout}s",
            pytrace=False,
        )
    assert result.returncode == 0, result.stderr


def test_cockpit_send_reenables_and_refresh_is_single_flight():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit send and refresh JavaScript")

    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    api_js = source[source.index("const apiTimeoutMs"): source.index("function action(")]
    action_js = source[source.index("function action("): source.index("$('#attach-file')")]
    refresh_fleet = source[
        source.index("async function refreshFleet() {") : source.index("$('#fleet-search').addEventListener")
    ]
    refresh_inbox = source[
        source.index("async function refreshInbox() {") : source.index("function buildInboxReplyForm")
    ]
    refresh_plans = source[
        source.index("async function refreshPlans() {") : source.index("function renderPlanList")
    ]
    refresh_centers = source[
        source.index("function refreshCenters() {") : source.index("$$('.navigation")
    ]
    refresh_reminders = source[
        source.index("async function refreshReminders() {") : source.index("const agentChat = ")
    ]
    send_js = source[
        source.index("$('#send-form').onsubmit") : source.index("$('#quick-keys')")
    ]
    inbox_form = source[
        source.index("function buildInboxReplyForm") : source.index("// Construct Markdown")
    ]
    script = (
        """
const assert = require('node:assert/strict');
const notices = [];
const notice = message => notices.push(message);
const state = {selected: 'sess:1', terminals: [{address: 'sess:1', name: 'worker'}]};
const centers = {items: [], plans: [], inboxKey: '', plansKey: ''};
const path = address => `/api/terminals/${encodeURIComponent(address)}`;
const addr = t => t.address;
const label = t => t.name || t.address;
const countBadge = () => {};
let renderInbox = () => {};
let renderPlanList = () => {};
let renderFleet = () => {};
const reconcileOpenTabs = () => {};
const text = (tag, value, className) => ({
  tag, value, className, type: '', disabled: false, textContent: String(value ?? ''),
});
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;
const sendText = {value: 'hello'};
const sendButton = {disabled: false, className: 'primary'};
const sendForm = {
  querySelector(sel) { return sel === 'button.primary' ? sendButton : null; },
};
const $ = id => {
  if (id === '#send-text') return sendText;
  if (id === '#send-force') return {checked: false};
  if (id === '#show-finished') return {checked: false};
  if (id === '#hidden-count') return {textContent: ''};
  if (id === '#send-form') return sendForm;
  return {checked: false, textContent: ''};
};
let apiCalls = [];
function hang(url) {
  apiCalls.push(url);
  return new Promise(() => {});
}
const document = {
  getElementById() { return null; },
  createElement(tag) {
    return {
      tag, className: '', value: '', disabled: false, children: [],
      setAttribute() {},
      addEventListener() {},
      append(...nodes) { this.children.push(...nodes); },
    };
  },
};
global.document = document;
async function run() {
"""
        + api_js
        + action_js
        + """
const realTimeout = AbortSignal.timeout.bind(AbortSignal);
AbortSignal.timeout = () => AbortSignal.abort(new Error('timed out'));
global.fetch = (url, options) => {
  if (options?.signal?.aborted) return Promise.reject(options.signal.reason || new Error('timed out'));
  return hang(url);
};

"""
        + "async function terminalAction(endpoint,body={}) { if(!state.selected) return; await api(`${path(state.selected)}/${endpoint}`,'POST',body); }\n"
        + send_js
        + inbox_form
        + """
await $('#send-form').onsubmit({
  preventDefault() {},
  currentTarget: sendForm,
  submitter: sendButton,
});
assert.equal(sendButton.disabled, false);
assert.equal(sendText.value, 'hello');
assert.ok(notices.some(message => /timed out/.test(String(message))));

const item = {id: 'q1', title: 'Question'};
const form = buildInboxReplyForm(item);
const replyButton = form.children.find(node => node.textContent === 'Send Reply');
const replyInput = form.children.find(node => node.tag === 'textarea');
replyInput.value = 'answer';
await form.onsubmit({preventDefault() {}, currentTarget: form});
assert.equal(replyButton.disabled, false);

AbortSignal.timeout = realTimeout;
apiCalls = [];
global.fetch = async url => {
  apiCalls.push(url);
  return {
    ok: true,
    json: async () => ({terminals: [], hidden_finished: 0, items: [], plans: [], unread_count: 0, pending_count: 0}),
  };
};
"""
        + refresh_fleet
        + refresh_inbox
        + refresh_plans
        + refresh_reminders
        + refresh_centers
        + """
const fleetCalls = () => apiCalls.filter(url => String(url).startsWith('/api/terminals')).length;
const fleetBefore = fleetCalls();
const fleetFlights = [refreshFleet(), refreshFleet(), refreshFleet()];
assert.equal(fleetCalls() - fleetBefore, 1);
await Promise.all(fleetFlights);
assert.equal(fleetCalls() - fleetBefore, 2);

// A render throw after an overlap set again must not leave again=true with no flight.
const realRenderFleet = renderFleet;
let fleetRenders = 0;
renderFleet = () => {
  fleetRenders += 1;
  if (fleetRenders === 1) throw new Error('render boom');
};
const thrownBefore = fleetCalls();
const first = refreshFleet();
const overlapped = refreshFleet();
assert.equal(refreshFleet.again, true);
await Promise.allSettled([first, overlapped]);
assert.equal(refreshFleet.flight, null);
assert.equal(refreshFleet.again, false);
assert.equal(fleetCalls() - thrownBefore, 2, 'coalesced refresh must run after the render throw');
await refreshFleet();
assert.equal(fleetCalls() - thrownBefore, 3);
renderFleet = realRenderFleet;

const realRenderInbox = renderInbox;
let inboxRenders = 0;
renderInbox = () => {
  inboxRenders += 1;
  if (inboxRenders === 1) throw new Error('inbox boom');
};
const inboxCalls = () => apiCalls.filter(url => url === '/api/inbox').length;
const inboxBefore = inboxCalls();
const inboxFirst = refreshInbox();
const inboxOverlap = refreshInbox();
await Promise.allSettled([inboxFirst, inboxOverlap]);
assert.equal(refreshInbox.flight, null);
assert.equal(refreshInbox.again, false);
assert.equal(inboxCalls() - inboxBefore, 2);
renderInbox = realRenderInbox;

const realRenderPlanList = renderPlanList;
let planRenders = 0;
renderPlanList = () => {
  planRenders += 1;
  if (planRenders === 1) throw new Error('plans boom');
};
const planCalls = () => apiCalls.filter(url => url === '/api/plans').length;
const planBefore = planCalls();
const planFirst = refreshPlans();
const planOverlap = refreshPlans();
await Promise.allSettled([planFirst, planOverlap]);
assert.equal(refreshPlans.flight, null);
assert.equal(refreshPlans.again, false);
assert.equal(planCalls() - planBefore, 2);
renderPlanList = realRenderPlanList;

const centerCalls = () => apiCalls.filter(url => url === '/api/inbox' || url === '/api/plans').length;
const centerBefore = centerCalls();
const centerFlights = [refreshCenters(), refreshCenters(), refreshCenters()];
assert.equal(centerCalls() - centerBefore, 2);
await Promise.all(centerFlights);
assert.ok(centerCalls() - centerBefore <= 4);
}
run().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )
    timeout = 60
    try:
        result = subprocess.run(
            [node, "-e", script], text=True, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"Node.js did not finish the Cockpit send/refresh checks within {timeout}s",
            pytrace=False,
        )
    assert result.returncode == 0, result.stderr


def test_agent_chat_live_history_status_and_chronological_scroll():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise AgentChat JavaScript")
    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text()
    render = source[
        source.index("function agentChatLiveMessages()") :
        source.index("async function refreshAgentChat(")
    ]
    script = """
const assert = require('node:assert/strict');
function element(value='') {
  return {textContent:value, children:[], dataset:{}, scrollTop:0, offsetTop:0, offsetHeight:100,
    clientHeight:300, get scrollHeight(){return this.children.length*100;},
    setAttribute(){},
    append(...items){for(const item of items){item.offsetTop=this.children.length*100;
      this.children.push(item);}},
    replaceChildren(...items){this.children=[]; this.append(...items);}};
}
const dom = {};
const $ = key => dom[key] ??= element();
const text = (tag, value) => element(value);
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;
const document = {createElement: tag => element()};
const harnessIcon = () => element();
const renderCenterMarkdown = value => element(value);
const status = session => session.status || 'idle';
const agentChat = {
  sessions: [{id:'live',name:'Active',live:true,status:'working'}, {id:'closed',name:'Closed',live:false}],
  messages: [{id:'one',session_id:'live',session_name:'Active',text:'Latest',timestamp:1},
             {id:'two',session_id:'closed',session_name:'Closed',text:'Previous',timestamp:0}],
  selected:'', defaultSession:'live', error:'', sending:false,
};
""" + render + """
renderAgentChat();
assert.deepEqual($('#agent-chat-filters').children.map(button=>button.textContent),
  ['All','Active']);
assert.equal($('#agent-chat-list').children.length, 1);
assert.equal($('#agent-chat-filters').children[1].children[0].textContent, 'working');
assert.equal($('#agent-chat-list').children[0].children[0].children[2].textContent, 'working');
assert.equal($('#agent-chat-target').textContent, 'Reply to: Active');
$('#agent-chat-filters').children[1].onclick();
assert.equal($('#agent-chat-list').children.length, 1);
agentChat.sessions[0].live = false;
renderAgentChat();
assert.equal(agentChat.selected, '');
assert.deepEqual($('#agent-chat-filters').children.map(button=>button.textContent), ['All']);
assert.equal($('#agent-chat-list').children.length, 1); // Empty state, no closed messages.
assert.equal($('#agent-chat-list').children[0].textContent,'No completed responses yet.');
assert.equal($('#agent-chat-send').disabled, true);
// The live session exposes all its retained responses in chronological order.
agentChat.sessions[0].live = true;
agentChat.messages = Array.from({length:65}, (_,index)=>({id:String(index),session_id:'live',
  session_name:'Active',text:`Message ${index}`,timestamp:1000-index}));
renderAgentChat();
const list = $('#agent-chat-list');
assert.equal(list.children.length,65);
assert.equal(list.children[0].dataset.messageId,'64');
assert.equal(list.children.at(-1).dataset.messageId,'0');
assert.equal(list.scrollTop,list.scrollHeight);
list.scrollTop = 1234;
agentChat.messages.unshift({id:'new',session_id:'live',session_name:'Active',text:'New',timestamp:1001});
renderAgentChat();
assert.equal(list.scrollTop,1234);
assert.equal(list.children.at(-1).dataset.messageId,'new');
list.scrollTop=list.scrollHeight-list.clientHeight;
agentChat.messages.unshift({id:'newer',session_id:'live',session_name:'Active',text:'Newer',
  timestamp:1002});
agentChat.sessions[0].status = 'idle';
renderAgentChat();
assert.equal(list.scrollTop,list.scrollHeight);
assert.equal(list.children.at(-1).dataset.messageId,'newer');
assert.equal($('#agent-chat-filters').children[1].children[0].textContent,'idle');
assert.equal(list.children.at(-1).children[0].children[2].textContent,'idle');
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
