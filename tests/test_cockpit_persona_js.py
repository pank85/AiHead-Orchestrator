import json
import shutil
import subprocess
from pathlib import Path

import pytest


def _extract_persona_js() -> str:
    app = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/app.js"
    source = app.read_text(encoding="utf-8")
    return source[source.index("// Keep Prompt, Decisions, and Launch settings independent.") :]


def test_cockpit_persona_launch_editor_js():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit persona JavaScript")

    persona_js = _extract_persona_js()
    script = (
        """
const assert = require('node:assert/strict');

function makeElement(tag = 'div', id = '') {
  const el = {
    tagName: tag.toUpperCase(),
    id,
    type: '',
    value: '',
    checked: false,
    disabled: false,
    hidden: false,
    textContent: '',
    className: '',
    returnValue: '',
    dataset: {},
    attrs: {},
    children: [],
    options: [],
    listeners: {},
    focused: false,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] ?? null; },
    removeAttribute(k) { delete this.attrs[k]; },
    focus() { this.focused = true; },
    reset() { this.wasReset = true; },
    showModal() { this.open = true; },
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
  };
  return el;
}

class Option {
  constructor(label, value = label) {
    this.label = label;
    this.textContent = label;
    this.value = value;
    this.disabled = false;
  }
}

const dom = {};
const $ = key => {
  if (!dom[key]) {
    const tag = key.includes('select') || key.includes('mode') || key.includes('source')
      || key.includes('harness') || key.includes('effort') ? 'select'
      : key.includes('dialog') ? 'dialog'
      : key.includes('form') ? 'form'
      : 'div';
    dom[key] = makeElement(tag, key.slice(1));
  }
  return dom[key];
};
for (const sel of [
  '#persona-launch-mode', '#persona-launch-model-source', '#persona-launch-harness',
  '#persona-launch-model-select', '#persona-launch-effort',
]) {
  dom[sel] = makeElement('select', sel.slice(1));
}
dom['#persona-launch-model-source'].options = [
  new Option('Inherit parent harness, model, and effort', 'inherit'),
  new Option('Use explicit settings', 'explicit'),
];
dom['#persona-launch-model-input'] = makeElement('input', 'persona-launch-model-input');
dom['#persona-launch-explicit-fields'] = makeElement('fieldset', 'persona-launch-explicit-fields');
dom['#persona-launch-model-label'] = makeElement('label', 'persona-launch-model-label');
dom['#persona-prompt'] = makeElement('textarea', 'persona-prompt');
dom['#persona-decisions'] = makeElement('textarea', 'persona-decisions');
for (const err of ['mode', 'model_source', 'harness', 'model', 'effort']) {
  dom[`#persona-launch-err-${err}`] = makeElement('p', `persona-launch-err-${err}`);
}
dom['#persona-launch-error'] = makeElement('p', 'persona-launch-error');
dom['#persona-launch-summary'] = makeElement('p', 'persona-launch-summary');
dom['#persona-launch-status'] = makeElement('p', 'persona-launch-status');
dom['#persona-prompt-status'] = makeElement('p', 'persona-prompt-status');
dom['#persona-decisions-status'] = makeElement('p', 'persona-decisions-status');
dom['#persona-status'] = makeElement('p', 'persona-status');
dom['#persona-prompt-dirty'] = makeElement('span', 'persona-prompt-dirty');
dom['#persona-decisions-dirty'] = makeElement('span', 'persona-decisions-dirty');
dom['#persona-launch-dirty'] = makeElement('span', 'persona-launch-dirty');
dom['#persona-discard-prompt'] = makeElement('button', 'persona-discard-prompt');
dom['#persona-discard-decisions'] = makeElement('button', 'persona-discard-decisions');
dom['#persona-discard-launch'] = makeElement('button', 'persona-discard-launch');

const action = fn => async e => { try { await fn(e); } catch (err) { dom['#persona-status'].textContent = err.message; } };
const fields = () => ({topic: 'T', decision: 'D', rationale: ''});
const confirm = () => true;

const launchOptions = {
  subagent: {
    flash_base: 'gemini-3-flash',
    encoded_effort_suffixes: ['-low', '-medium', '-high', '-max', '-xhigh'],
    harnesses: [
      {id: 'agy', label: 'Antigravity', supported: true, enabled: true, blocked_reason: null, allowed_models: ['flash', 'pro'], supported_efforts: ['low', 'medium', 'high', 'max'], effort_hint: null, model_hint: 'Use a native tier ID: flash_lite, flash, or pro.'},
      {id: 'pi', label: 'Pi', supported: true, enabled: true, blocked_reason: null, allowed_models: null, supported_efforts: ['low', 'medium', 'high', 'max'], effort_hint: null, model_hint: 'Exact provider/model ID.'},
      {id: 'codex', label: 'Codex', supported: false, enabled: true, blocked_reason: 'Harness has no native reviewer adapter.', allowed_models: null, supported_efforts: [], effort_hint: 'Harness has no native reviewer adapter.', model_hint: null},
    ],
  },
  oneshot: {
    flash_base: 'gemini-3-flash',
    encoded_effort_suffixes: ['-low', '-medium', '-high', '-max', '-xhigh'],
    harnesses: [
      {id: 'pi', label: 'Pi', supported: true, enabled: true, blocked_reason: null, allowed_models: ['openai/gpt-5', 'anthropic/claude-sonnet'], supported_efforts: ['low', 'medium', 'high', 'max'], effort_hint: null, model_hint: 'Format: provider/model.'},
      {id: 'agy', label: 'Antigravity', supported: true, enabled: true, blocked_reason: null, allowed_models: null, supported_efforts: ['low', 'medium', 'high'], effort_hint: null, model_hint: 'Enter agy model slug.'},
      {id: 'opencode', label: 'OpenCode', supported: true, enabled: true, blocked_reason: null, allowed_models: [], supported_efforts: [], effort_hint: 'Explicit effort is unsupported for this one-shot route.', model_hint: 'Format: provider/model.'},
      {id: 'gemini', label: 'Gemini', supported: false, enabled: true, blocked_reason: 'Gemini one-shot route is unavailable.', allowed_models: null, supported_efforts: [], effort_hint: 'Gemini one-shot route is unavailable.', model_hint: null},
    ],
  },
};

let serverState = {
  id: 'human-architect',
  name: 'persona-human-architect',
  prompt: 'initial prompt',
  default_prompt: 'default prompt',
  is_custom: true,
  prompt_path: '/tmp/p/human-architect.md',
  decisions: 'initial decisions\\n',
  decisions_path: '/tmp/p/decisions.md',
  launch_spec: {mode: 'subagent', model_source: 'inherit', harness: null, model: null, effort: null},
  launch_error: null,
  launch_options: launchOptions,
};
const apiCalls = [];
let nextError = null;
const api = async (url, method = 'GET', body = undefined) => {
  apiCalls.push({url, method, body});
  if (nextError) { const e = nextError; nextError = null; throw e; }
  if (method === 'PUT' && body?.prompt !== undefined) serverState = {...serverState, prompt: body.prompt};
  if (method === 'PUT' && body?.decisions !== undefined) serverState = {...serverState, decisions: body.decisions};
  if (method === 'PUT' && Object.hasOwn(body || {}, 'launch_spec')) {
    serverState = {
      ...serverState,
      launch_spec: body.launch_spec === null
        ? {mode: 'subagent', model_source: 'inherit', harness: null, model: null, effort: null}
        : body.launch_spec,
      launch_error: null,
    };
  }
  if (url === '/api/persona/reset') serverState = {...serverState, prompt: 'default prompt', is_custom: false};
  if (url === '/api/persona/decisions') serverState = {...serverState, decisions: serverState.decisions + '## added\\n'};
  return JSON.parse(JSON.stringify(serverState));
};
"""
        + persona_js
        + """
async function run() {
  await loadPersona();

  // 1. Default inherit hides & disables explicit controls
  assert.equal($('#persona-launch-explicit-fields').hidden, true);
  assert.equal($('#persona-launch-explicit-fields').disabled, true);
  assert.equal($('#persona-launch-harness').disabled, true);
  assert.equal($('#persona-launch-dirty').textContent, 'Saved');

  // 2. Prompt & Decisions dirty states are independent from Launch
  $('#persona-prompt').value = 'edited prompt';
  $('#persona-prompt').dispatchEvent({type: 'input'});
  $('#persona-decisions').value = 'edited decisions';
  $('#persona-decisions').dispatchEvent({type: 'input'});
  assert.equal($('#persona-prompt-dirty').textContent, 'Unsaved changes');
  assert.equal($('#persona-decisions-dirty').textContent, 'Unsaved changes');
  assert.equal($('#persona-launch-dirty').textContent, 'Saved');

  // 3. Oneshot forces explicit and disables inherit option
  $('#persona-launch-mode').value = 'oneshot';
  $('#persona-launch-mode').dispatchEvent({type: 'change'});
  assert.equal($('#persona-launch-model-source').value, 'explicit');
  assert.equal($('#persona-launch-model-source').options[0].disabled, true);
  assert.match($('#persona-launch-mode-hint').textContent, /require explicit/i);
  assert.equal($('#persona-launch-explicit-fields').hidden, false);
  assert.equal($('#persona-launch-dirty').textContent, 'Unsaved changes');

  // 4. Harness with allowlist shows <select> with no pre-selected model
  $('#persona-launch-harness').value = 'pi';
  $('#persona-launch-harness').dispatchEvent({type: 'change'});
  assert.equal($('#persona-launch-model-select').hidden, false);
  assert.equal($('#persona-launch-model-input').hidden, true);
  assert.equal($('#persona-launch-model-select').value, '');
  assert.deepEqual(
    $('#persona-launch-model-select').options.map(o => o.value),
    ['', 'openai/gpt-5', 'anthropic/claude-sonnet'],
  );

  // Select model & effort
  $('#persona-launch-model-select').value = 'openai/gpt-5';
  $('#persona-launch-model-select').dispatchEvent({type: 'change'});
  $('#persona-launch-effort').value = 'high';
  $('#persona-launch-effort').dispatchEvent({type: 'change'});

  // 5. Validation failure keeps draft, marks & focuses offending field, leaves prompt/decisions untouched
  const validationErr = new Error('Model is denied by project policy');
  validationErr.code = 'invalid_persona_launch';
  validationErr.field = 'launch_spec.model';
  nextError = validationErr;
  await $('#persona-launch-form').onsubmit({preventDefault() {}});
  assert.equal($('#persona-launch-err-model').hidden, false);
  assert.equal($('#persona-launch-err-model').textContent, 'Model is denied by project policy');
  assert.equal($('#persona-launch-model-select').getAttribute('aria-invalid'), 'true');
  assert.match($('#persona-launch-model-select').getAttribute('aria-describedby'), /persona-launch-err-model/);
  assert.equal($('#persona-launch-model-select').focused, true);
  assert.equal($('#persona-launch-model-select').value, 'openai/gpt-5');
  assert.equal($('#persona-prompt').value, 'edited prompt');
  assert.equal($('#persona-decisions').value, 'edited decisions');

  // 6. Successful save sends ONLY launch_spec and leaves prompt/decisions drafts intact
  await $('#persona-launch-form').onsubmit({preventDefault() {}});
  const saveCall = apiCalls.at(-1);
  assert.equal(saveCall.url, '/api/persona');
  assert.equal(saveCall.method, 'PUT');
  assert.deepEqual(Object.keys(saveCall.body), ['launch_spec']);
  assert.deepEqual(saveCall.body.launch_spec, {
    mode: 'oneshot',
    model_source: 'explicit',
    harness: 'pi',
    model: 'openai/gpt-5',
    effort: 'high',
  });
  assert.equal($('#persona-launch-dirty').textContent, 'Saved');
  assert.equal($('#persona-prompt').value, 'edited prompt');
  assert.equal($('#persona-decisions').value, 'edited decisions');

  // 7. Switching to harness with empty allowlist & no effort clears dependent fields
  $('#persona-launch-harness').value = 'opencode';
  $('#persona-launch-harness').dispatchEvent({type: 'change'});
  assert.equal($('#persona-launch-model-select').disabled, true);
  assert.equal($('#persona-launch-effort').disabled, true);
  assert.equal(personaLaunchDraft.model, '');
  assert.equal(personaLaunchDraft.effort, '');
  assert.match($('#persona-launch-model-hint').textContent, /no models/i);

  // 8. Discard launch restores saved snapshot
  $('#persona-discard-launch').onclick();
  assert.equal(personaLaunchDraft.harness, 'pi');
  assert.equal(personaLaunchDraft.model, 'openai/gpt-5');
  assert.equal($('#persona-launch-dirty').textContent, 'Saved');

  // 9. Switching to subagent + explicit explains harness must match calling agent
  $('#persona-launch-mode').value = 'subagent';
  $('#persona-launch-mode').dispatchEvent({type: 'change'});
  assert.match($('#persona-launch-mode-hint').textContent, /match the calling agent/i);
  assert.equal($('#persona-launch-model-source').options[0].disabled, false);

  // 10. Restore launch defaults sends PUT {launch_spec: null} and preserves prompt/decisions drafts
  $('#persona-restore-launch').onclick();
  $('#persona-launch-reset-dialog').returnValue = 'restore';
  await $('#persona-launch-reset-dialog').listeners.close[0]({});
  const resetCall = apiCalls.at(-1);
  assert.equal(resetCall.url, '/api/persona');
  assert.equal(resetCall.method, 'PUT');
  assert.deepEqual(resetCall.body, {launch_spec: null});
  assert.equal($('#persona-prompt').value, 'edited prompt');
  assert.equal($('#persona-decisions').value, 'edited decisions');

  // 11. XSS-like error message is assigned via textContent only
  serverState.launch_error = {error: '<img src=x onerror=alert(1)>', code: 'repairable_persona_launch', field: 'launch_spec'};
  serverState.launch_spec = null;
  await loadPersona();
  assert.equal($('#persona-launch-error').textContent, '<img src=x onerror=alert(1)>');
  assert.equal($('#persona-launch-error').hidden, false);

  // 12. Prompt reset stays prompt-only
  $('#persona-reset').onclick();
  $('#persona-reset-dialog').returnValue = 'reset';
  await $('#persona-reset-dialog').listeners.close[0]({});
  assert.equal(apiCalls.at(-1).url, '/api/persona/reset');

  // 13. Typing an effort-encoded agy slug updates effort disabled/hint & clears stale errors without moving focus
  $('#persona-launch-mode').value = 'oneshot';
  $('#persona-launch-mode').dispatchEvent({type: 'change'});
  $('#persona-launch-harness').value = 'agy';
  $('#persona-launch-harness').dispatchEvent({type: 'change'});
  assert.equal($('#persona-launch-model-input').hidden, false);
  $('#persona-launch-model-input').value = 'gemini-3.8-flash';
  $('#persona-launch-model-input').dispatchEvent({type: 'input'});
  assert.equal($('#persona-launch-effort').disabled, false);
  $('#persona-launch-effort').value = 'high';
  $('#persona-launch-effort').dispatchEvent({type: 'change'});
  // Simulate stale validation error state on modelInput & effortEl
  $('#persona-launch-model-input').setAttribute('aria-invalid', 'true');
  $('#persona-launch-model-input').setAttribute('aria-describedby', 'persona-launch-model-hint persona-launch-err-model');
  $('#persona-launch-effort').setAttribute('aria-invalid', 'true');
  $('#persona-launch-err-effort').hidden = false;
  $('#persona-launch-err-effort').textContent = 'Conflicting effort';
  $('#persona-launch-model-input').focused = true;
  $('#persona-launch-effort').focused = false;
  // Type effort-encoded slug
  $('#persona-launch-model-input').value = 'gemini-3.8-flash-high';
  $('#persona-launch-model-input').dispatchEvent({type: 'input'});
  assert.equal(personaLaunchDraft.effort, '');
  assert.equal($('#persona-launch-effort').value, '');
  assert.equal($('#persona-launch-effort').disabled, true);
  assert.match($('#persona-launch-effort-hint').textContent, /already encoded/i);
  assert.equal($('#persona-launch-model-input').getAttribute('aria-invalid'), 'false');
  assert.equal($('#persona-launch-effort').getAttribute('aria-invalid'), 'false');
  assert.equal($('#persona-launch-err-effort').hidden, true);
  assert.equal($('#persona-launch-err-effort').textContent, '');
  assert.equal($('#persona-launch-model-input').focused, true);
  assert.equal($('#persona-launch-effort').focused, false);
  // Backspace back to base slug restores effort control
  $('#persona-launch-model-input').value = 'gemini-3.8-flash';
  $('#persona-launch-model-input').dispatchEvent({type: 'input'});
  assert.equal($('#persona-launch-effort').disabled, false);
  assert.match($('#persona-launch-effort-hint').textContent, /Harness default/i);

  // 14. flash_base fallback defaults to 'gemini-3.8-flash'
  const prevOneshot = personaLaunchOptions.oneshot;
  personaLaunchOptions.oneshot = {encoded_effort_suffixes: ['-flash', '-high']};
  assert.equal(isPersonaModelEffortEncoded('agy', 'gemini-3.8-flash', 'oneshot'), false);
  assert.equal(isPersonaModelEffortEncoded('agy', 'gemini-3.8-flash-high', 'oneshot'), true);
  personaLaunchOptions.oneshot = prevOneshot;
}
run().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )

    result = subprocess.run([node, "-e", script], text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_focused_settings_ux_navigation_and_draft_isolation():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise settings.js")

    settings_js = (
        Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/settings.js"
    )
    script = f"""
import assert from 'node:assert/strict';
import {{createSettingsController}} from {json.dumps(settings_js.as_uri())};

class FakeNode {{
  constructor(tag, id = '') {{
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentElement = null;
    this.parentNode = null;
    this.attrs = {{}};
    this.dataset = {{}};
    this.listeners = {{}};
    this.textContent = '';
    this.className = '';
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.open = false;
    this.tabIndex = 0;
    this.focused = false;
  }}
  setAttribute(k, v) {{
    this.attrs[k] = String(v);
    if (k === 'id') this.id = String(v);
    if (k.startsWith('data-')) {{
      const prop = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[prop] = String(v);
    }}
  }}
  getAttribute(k) {{ return this.attrs[k] ?? null; }}
  removeAttribute(k) {{ delete this.attrs[k]; }}
  focus() {{ this.focused = true; }}
  addEventListener(ev, fn) {{ (this.listeners[ev] ??= []).push(fn); }}
  dispatch(ev, event = {{}}) {{
    const e = {{preventDefault() {{}}, target: this, currentTarget: this, ...event}};
    for (const fn of this.listeners[ev] || []) fn(e);
  }}
  append(...nodes) {{
    for (const child of nodes) {{
      if (child === null || child === undefined || typeof child === 'string') continue;
      if (child.parentNode) child.parentNode.children = child.parentNode.children.filter(c => c !== child);
      child.parentNode = this;
      child.parentElement = this;
      this.children.push(child);
    }}
  }}
  replaceChildren(...nodes) {{
    for (const c of this.children) {{ c.parentNode = null; c.parentElement = null; }}
    this.children = [];
    this.append(...nodes);
  }}
  querySelectorAll(sel) {{
    const out = [];
    const walk = node => {{
      for (const c of node.children) {{
        if (sel === '[role="tab"]' && c.attrs.role === 'tab') out.push(c);
        if (sel === '[data-settings-tab]' && c.dataset.settingsTab) out.push(c);
        if (sel === '[data-field-key]' && c.attrs['data-field-key'] !== undefined) out.push(c);
        walk(c);
      }}
    }};
    walk(this);
    return out;
  }}
  querySelector(sel) {{
    const walk = node => {{
      for (const c of node.children) {{
        if (sel.startsWith('#') && c.id === sel.slice(1)) return c;
        if (sel.startsWith('[data-field-key="')) {{
          const key = sel.slice('[data-field-key="'.length, -2);
          if (c.attrs['data-field-key'] === key) return c;
        }}
        const found = walk(c);
        if (found) return found;
      }}
      return null;
    }};
    return walk(this);
  }}
}}

const root = new FakeNode('body');
const ids = [
  'view-settings', 'settings-tabs', 'settings-save-bar', 'settings-dirty-chip',
  'settings-dirty-sections', 'settings-save-status', 'settings-reload-btn',
  'settings-reset-btn', 'settings-save-btn', 'settings-error-banner',
  'settings-system-dirty-note', 'settings-config-path',
  'settings-dest-aihead', 'settings-dest-workflows', 'settings-dest-models',
  'settings-dest-voice', 'settings-dest-system',
  'settings-workflow-selector', 'settings-system-selector',
  'settings-panel-aihead', 'settings-panel-ergo', 'settings-panel-orchestration',
  'settings-panel-council', 'settings-panel-herdr-master', 'settings-panel-delegation',
  'settings-panel-available', 'settings-panel-harnesses', 'settings-panel-stt',
  'settings-panel-devices', 'settings-panel-diagnostics', 'settings-harnesses-config-list',
];
const nodes = Object.fromEntries(ids.map(id => [id, new FakeNode('div', id)]));
for (const n of Object.values(nodes)) root.append(n);

globalThis.document = {{
  createElement: tag => new FakeNode(tag),
  createTextNode: txt => String(txt),
  querySelector: sel => root.querySelector(sel),
  querySelectorAll: sel => root.querySelectorAll(sel),
  addEventListener: () => {{}},
}};

const snap = {{
  config_path: '/tmp/.herdr-master.toml',
  config_exists: true,
  inherited_paths: [],
  revision: 'r1',
  values: {{
    aihead: {{
      binding: {{kind: 'pi', model: 'openai/m1', effort: 'high'}},
      enabled: true, mode: null, split: true, autonomy: 'routine',
      brief_before_action: true, close_foreign_tabs: false,
      dangerously_skip_permissions: false, automode: false,
      use_merge_requests: true, routing_profile: 'balanced',
    }},
    delegation: {{kind: 'pi', model: '', effort: null}},
    ergo: {{
      custom_coordinator: false,
      coordinator: {{kind: 'pi', model: 'openai/m1', effort: 'medium'}},
      scout: {{kind: 'pi', model: 'openai/m1', effort: 'medium'}},
      architect: {{kind: 'pi', model: 'openai/m1', effort: 'high'}},
      reviewer: {{kind: 'pi', model: 'openai/m1', effort: 'medium'}},
      worker_mode: 'inherit',
    }},
    orchestration: {{harness: 'agy', agy_mode: 'subagents', worker_mode: 'inherit', profiles: {{}}}},
    council: {{
      coordinator: {{kind: 'pi', model: 'openai/m1', effort: 'medium'}},
      scout: {{kind: 'pi', model: 'openai/m1', effort: 'medium'}},
      members: [
        {{label: 'c1', kind: 'pi', model: 'openai/m1', effort: 'medium', enabled: true, order: 0}},
        {{label: 'c2', kind: 'pi', model: 'openai/m1', effort: 'medium', enabled: true, order: 1}},
      ],
    }},
    herdr_master: {{custom_coordinator: false, coordinator: {{kind: 'pi', model: 'openai/m1', effort: 'medium'}}}},
    available: {{local: null, effective: {{herdr: {{}}, native: {{}}, coders: {{}}}}, source: 'none'}},
    evaluation: {{billing: {{}}, effective_billing: {{pi: 'api'}}}},
    ratings: {{effective: {{}}, local: {{}}}},
    harnesses: {{}},
    effective_harnesses: {{pi: true}},
    stt: {{enabled: false, provider: 'auto', uri: 'tcp://127.0.0.1:10300', model: 'whisper-1', language: 'auto', allowed_languages: [], timeout_seconds: 60, max_seconds: 120, auto_send: false, api_key_set: false, api_key_source: 'none', env_overrides: []}},
  }},
  catalog: {{
    herdr_harnesses: [{{value: 'pi', label: 'Pi'}}],
    native_harnesses: [{{value: 'agy', label: 'Antigravity'}}],
    herdr_models: {{pi: [{{value: 'openai/m1', label: 'openai/m1'}}]}},
    native_models: {{agy: [{{value: 'pro', label: 'pro'}}]}},
    efforts_by_harness: {{pi: {{herdr: ['low', 'medium', 'high']}}}},
    flash_base: 'gemini-3-flash',
    encoded_effort_suffixes: ['-low', '-medium', '-high'],
    routing_profiles: ['balanced', 'quality', 'fast', 'frugal'],
    worker_modes: ['inherit', 'balanced', 'quality', 'fast', 'frugal'],
    billing_tiers: ['api', 'subscription', 'free'],
    default_orchestration_models: {{}},
  }},
}};

const ctrl = createSettingsController({{
  api: async (url, method) => {{
    if (url === '/api/settings' && (!method || method === 'GET')) return JSON.parse(JSON.stringify(snap));
    if (url === '/api/settings' && method === 'PUT') {{
      const e = new Error('Validation failed');
      e.field_errors = {{'ergo.scout': 'Bad scout model'}};
      throw e;
    }}
    return {{}};
  }},
  notice: () => {{}},
}});
ctrl.init();
await ctrl.load();

// 1. Exactly 5 focused destinations with aria-current="page"
const destButtons = nodes['settings-tabs'].children;
assert.deepEqual(destButtons.map(b => b.dataset.settingsTab), ['aihead', 'workflows', 'models', 'voice', 'system']);
assert.equal(destButtons[0].getAttribute('aria-current'), 'page');
assert.equal(nodes['settings-save-bar'].hidden, false);

// 2. Keyboard navigation wraps & updates aria-current
nodes['settings-tabs'].dispatch('keydown', {{key: 'ArrowLeft'}});
assert.equal(ctrl.getState().activeTab, 'system');
assert.equal(nodes['settings-save-bar'].hidden, true);
assert.equal(destButtons[4].getAttribute('aria-current'), 'page');
nodes['settings-tabs'].dispatch('keydown', {{key: 'Home'}});
assert.equal(ctrl.getState().activeTab, 'aihead');
assert.equal(nodes['settings-save-bar'].hidden, false);

// 3. Workflow sub-selector switches one workflow panel at a time
ctrl.switchTab('workflows');
assert.equal(nodes['settings-panel-ergo'].hidden, false);
assert.equal(nodes['settings-panel-council'].hidden, true);
nodes['settings-workflow-selector'].dispatch('keydown', {{key: 'ArrowRight'}});
assert.equal(nodes['settings-panel-ergo'].hidden, true);
assert.equal(nodes['settings-panel-orchestration'].hidden, false);

// 4. Honest button labels & accessible dirty indicator on System & tabs
ctrl.setHarnessEnabled('pi', false);
assert.equal(nodes['settings-save-btn'].textContent, 'Save all settings changes');
assert.equal(nodes['settings-reset-btn'].textContent, 'Discard unsaved edits');
assert.match(nodes['settings-dirty-sections'].textContent, /Models/);
const modelsTabBtn = destButtons.find(b => b.dataset.settingsTab === 'models');
assert.equal(modelsTabBtn.dataset.dirty, 'true');
assert.equal(modelsTabBtn.children.length, 3);
assert.equal(modelsTabBtn.children[0].textContent, 'Models');
assert.equal(modelsTabBtn.children[1].getAttribute('aria-hidden'), 'true');
assert.equal(modelsTabBtn.children[2].className, 'sr-only');
assert.equal(modelsTabBtn.children[2].textContent, ' (unsaved)');
assert.equal(modelsTabBtn.textContent.includes('•'), false);
ctrl.switchTab('system');
assert.equal(nodes['settings-save-bar'].hidden, true);
assert.equal(nodes['settings-system-dirty-note'].hidden, false);

// 5. Failed save focuses error summary and links back to collapsed workflow field
await ctrl.save();
assert.equal(nodes['settings-error-banner'].hidden, false);
assert.equal(nodes['settings-error-banner'].focused, true);
const errorLink = nodes['settings-error-banner'].children[1].children[0].children[0];
errorLink.dispatch('click');
assert.equal(ctrl.getState().activeTab, 'workflows');
assert.equal(ctrl.getState().activeWorkflow, 'ergo');
assert.equal(ctrl.getState().openErgoRoles.has('scout'), true);

// 6. focusErrorField matches data-field-key via querySelectorAll even with CSS metacharacters
const specialKey = 'ergo.scout["special]';
const detailsWrap = new FakeNode('details');
detailsWrap.open = false;
const specialTarget = new FakeNode('input');
specialTarget.setAttribute('data-field-key', specialKey);
detailsWrap.append(specialTarget);
const origQuerySelector = globalThis.document.querySelector;
const origQuerySelectorAll = globalThis.document.querySelectorAll;
globalThis.document.querySelector = sel => {{
  if (sel.includes('data-field-key')) throw new Error('Should not use raw querySelector for data-field-key');
  return origQuerySelector(sel);
}};
globalThis.document.querySelectorAll = sel => {{
  if (sel === '[data-field-key]') return [specialTarget];
  return origQuerySelectorAll(sel);
}};
const ctrl2 = createSettingsController({{
  api: async (url, method) => {{
    if (url === '/api/settings' && (!method || method === 'GET')) return JSON.parse(JSON.stringify(snap));
    if (url === '/api/settings' && method === 'PUT') {{
      const e = new Error('Validation failed');
      e.field_errors = {{[specialKey]: 'Bad special key'}};
      throw e;
    }}
    return {{}};
  }},
  notice: () => {{}},
}});
await ctrl2.load();
ctrl2.setHarnessEnabled('pi', false);
await ctrl2.save();
const specialLink = nodes['settings-error-banner'].children[1].children[0].children[0];
specialLink.dispatch('click');
assert.equal(detailsWrap.open, true);
assert.equal(specialTarget.focused, true);
// Clean transition clears dirty indicator spans
await ctrl2.load({{force: true}});
assert.equal(modelsTabBtn.dataset.dirty, 'false');
assert.equal(modelsTabBtn.children.length, 0);
assert.equal(modelsTabBtn.textContent, 'Models');
globalThis.document.querySelector = origQuerySelector;
globalThis.document.querySelectorAll = origQuerySelectorAll;
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script], text=True, capture_output=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
