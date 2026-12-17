import shutil
import subprocess
from pathlib import Path

import pytest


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
    return "\n".join([session_name, load_folders, folder_browser, update, submit])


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
  // 1. launcherSessionName trims whitespace and trailing slashes
  assert.equal(launcherSessionName('agent', '  /host/repo/  '), 'agent-repo');
  assert.equal(launcherSessionName('shell', '  ~/workspace/app/// '), 'shell-app');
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
