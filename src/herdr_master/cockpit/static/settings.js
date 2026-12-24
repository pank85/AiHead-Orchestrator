/**
 * Full `aihead --setup` parity editor for the Web Cockpit Settings view.
 * Safe DOM rendering only (no unsafe innerHTML).
 */

const SETTINGS_TABS = [
  {id: 'aihead', label: 'AiHead', kind: 'draft'},
  {id: 'workflows', label: 'Workflows', kind: 'draft'},
  {id: 'models', label: 'Models', kind: 'draft'},
  {id: 'voice', label: 'Voice', kind: 'draft'},
  {id: 'system', label: 'System', kind: 'immediate'},
];

const WORKFLOW_SUBTABS = [
  {id: 'ergo', label: 'Ergo'},
  {id: 'orchestration', label: 'Orchestration'},
  {id: 'council', label: 'Council'},
  {id: 'herdr-master', label: 'Herdr-Master'},
  {id: 'delegation', label: 'Direct delegation'},
];

const SYSTEM_SUBTABS = [
  {id: 'harnesses', label: 'Host maintenance'},
  {id: 'devices', label: 'Devices & auth'},
  {id: 'diagnostics', label: 'Diagnostics'},
];

const LEGACY_TAB_MAP = {
  aihead: {dest: 'aihead'},
  workflows: {dest: 'workflows'},
  ergo: {dest: 'workflows', workflow: 'ergo'},
  orchestration: {dest: 'workflows', workflow: 'orchestration'},
  council: {dest: 'workflows', workflow: 'council'},
  'herdr-master': {dest: 'workflows', workflow: 'herdr-master'},
  delegation: {dest: 'workflows', workflow: 'delegation'},
  models: {dest: 'models'},
  available: {dest: 'models'},
  voice: {dest: 'voice'},
  stt: {dest: 'voice'},
  system: {dest: 'system'},
  harnesses: {dest: 'system', system: 'harnesses'},
  devices: {dest: 'system', system: 'devices'},
  diagnostics: {dest: 'system', system: 'diagnostics'},
};

function sectionForFieldKey(fieldKey) {
  const key = String(fieldKey || '');
  if (key.startsWith('aihead')) return 'AiHead';
  if (
    key.startsWith('ergo')
    || key.startsWith('orchestration')
    || key.startsWith('council')
    || key.startsWith('herdr_master')
    || key.startsWith('delegation')
  ) {
    return 'Workflows';
  }
  if (
    key.startsWith('available')
    || key.startsWith('harnesses')
    || key.startsWith('ratings')
    || key.startsWith('evaluation')
  ) {
    return 'Models';
  }
  if (key.startsWith('stt')) return 'Voice';
  return null;
}

function targetForFieldKey(fieldKey) {
  const key = String(fieldKey || '');
  if (key.startsWith('aihead')) return {dest: 'aihead'};
  if (key.startsWith('ergo')) return {dest: 'workflows', workflow: 'ergo'};
  if (key.startsWith('orchestration')) return {dest: 'workflows', workflow: 'orchestration'};
  if (key.startsWith('council')) return {dest: 'workflows', workflow: 'council'};
  if (key.startsWith('herdr_master')) return {dest: 'workflows', workflow: 'herdr-master'};
  if (key.startsWith('delegation')) return {dest: 'workflows', workflow: 'delegation'};
  if (
    key.startsWith('available')
    || key.startsWith('harnesses')
    || key.startsWith('ratings')
    || key.startsWith('evaluation')
  ) {
    return {dest: 'models'};
  }
  if (key.startsWith('stt')) return {dest: 'voice'};
  return {dest: 'aihead'};
}

const ROUTING_HINTS = {
  balanced: 'Match model & effort to task complexity',
  quality: 'Prefer highest intelligence & coding ratings',
  fast: 'Prefer highest speed & low latency',
  frugal: 'Prefer highest cost efficiency / free routes',
};

const WORKER_MODE_HINTS = {
  inherit: 'Follow AiHead routing profile (or balanced standalone)',
  ...ROUTING_HINTS,
};

const BILLING_LABELS = {
  api: 'api — pay-per-token API pricing',
  subscription: 'subscription — included subscription quota',
  free: 'free — free route / $0 marginal cost',
};

const CUSTOM_MODEL_SENTINEL = '__custom__';

function deepClone(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'className') node.className = v;
    else if (k === 'textContent') node.textContent = String(v);
    else if (k === 'checked' || k === 'disabled' || k === 'hidden' || k === 'selected') node[k] = Boolean(v);
    else if (k === 'value') node.value = String(v);
    else node.setAttribute(k, String(v));
  }
  for (const child of children) {
    if (child !== undefined && child !== null && child !== false) {
      node.append(typeof child === 'string' ? document.createTextNode(child) : child);
    }
  }
  return node;
}

export function splitEffortSuffix(modelId, suffixes = ['-low', '-medium', '-high', '-max', '-xhigh']) {
  const text = String(modelId || '').trim();
  const lower = text.toLowerCase();
  for (const suffix of suffixes) {
    if (lower.endsWith(suffix) && text.length > suffix.length) {
      return {base: text.slice(0, -suffix.length), effort: suffix.slice(1)};
    }
  }
  return {base: text, effort: null};
}

export function herdrEffortSeparate(kind, model, catalog) {
  if (kind !== 'agy') return true;
  const flashBase = catalog?.flash_base || 'gemini-3-flash';
  const suffixes = catalog?.encoded_effort_suffixes || ['-low', '-medium', '-high', '-max', '-xhigh'];
  const slug = String(model || '').trim().toLowerCase();
  if (!slug) return true;
  if (slug === flashBase.toLowerCase()) return true;
  if (suffixes.some(s => slug.endsWith(s))) return false;
  const efforts = catalog?.efforts_by_harness?.[kind]?.herdr || [];
  return efforts.length > 0;
}

export function allowedEffortsFor(kind, model, catalog) {
  const flashBase = catalog?.flash_base || 'gemini-3-flash';
  const entry = catalog?.efforts_by_harness?.[kind];
  if (!entry) return ['low', 'medium', 'high', 'max'];
  if (kind === 'agy' && String(model || '').trim() === flashBase) {
    return entry.flash_base?.length ? entry.flash_base : ['low', 'medium', 'high'];
  }
  return entry.herdr || [];
}

export function groupAvailableModels(models, harness, mode, catalog) {
  if (harness === 'agy' && mode === 'herdr') {
    const suffixes = catalog?.encoded_effort_suffixes || ['-low', '-medium', '-high', '-max', '-xhigh'];
    const map = new Map();
    for (const item of models) {
      const id = String(item.value);
      const {base} = splitEffortSuffix(id, suffixes);
      if (!map.has(base)) map.set(base, {label: base, ids: [], items: []});
      const entry = map.get(base);
      entry.ids.push(id);
      entry.items.push(item);
    }
    return [...map.values()];
  }
  return models.map(item => ({label: String(item.label || item.value), ids: [String(item.value)], items: [item]}));
}

export function mergeAvailablePreview(effective, local) {
  if (!effective && !local) return null;
  const out = effective ? deepClone(effective) : {};
  if (!local || typeof local !== 'object') return out;
  for (const mode of ['herdr', 'native', 'core']) {
    if (local[mode] && typeof local[mode] === 'object') {
      out[mode] = {...(out[mode] || {}), ...deepClone(local[mode])};
    }
  }
  if (local.coders && typeof local.coders === 'object') {
    out.coders = out.coders ? deepClone(out.coders) : {};
    for (const mode of ['herdr', 'native', 'core']) {
      if (local.coders[mode] && typeof local.coders[mode] === 'object') {
        out.coders[mode] = {...(out.coders[mode] || {}), ...deepClone(local.coders[mode])};
      }
    }
  }
  return out;
}

export function createSettingsController({api, notice, onSaved, onHarnessesChanged, onModelsRefreshed}) {
  const ctx = {
    loaded: false,
    saving: false,
    activeTab: 'aihead',
    activeWorkflow: 'ergo',
    activeSystemTab: 'harnesses',
    snapshot: null,
    draft: null,
    dirty: false,
    dirtySections: new Set(),
    availableDirty: false,
    harnessesDirty: false,
    sttDirty: false,
    sttTomlDirty: false,
    sttApiKeyDraft: '',
    sttClearApiKey: false,
    sttTesting: false,
    sttTestResult: null,
    ratingsUpdates: {},
    workerTierOverrides: new Map(), // key "harness::modelId" -> {harness, model_id, tier, mode}
    fieldErrors: {},
    topError: '',
    statusText: '',
    view: {
      scope: 'roles', // 'roles' | 'coders'
      mode: 'herdr', // 'herdr' | 'native' | 'core'
      harness: '',
      search: '',
    },
    coderPreview: null,
    coderPreviewReq: 0,
    refreshingAll: false,
    refreshingHarnesses: new Set(),
    modelRefreshStatus: '',
    modelRefreshAt: null,
    modelRefreshedByHarness: {},
    evaluating: false,
    aiheadStatusSlot: null,
    openErgoRoles: new Set(),
    openCouncilMembers: new Set(),
  };

  const $ = sel => document.querySelector(sel);

  function defaultSttValue() {
    return {
      enabled: false,
      provider: 'auto',
      uri: 'tcp://127.0.0.1:10300',
      model: 'whisper-1',
      language: 'auto',
      allowed_languages: [],
      timeout_seconds: 60.0,
      max_seconds: 120,
      auto_send: false,
      api_key_set: false,
      api_key_source: 'none',
      env_overrides: [],
    };
  }

  function cloneDraftFromSnapshot(snap) {
    const v = deepClone(snap.values);
    return {
      aihead: v.aihead,
      delegation: v.delegation,
      ergo: v.ergo,
      orchestration: v.orchestration,
      council: v.council,
      herdr_master: v.herdr_master,
      available: v.available.local !== null ? deepClone(v.available.local) : null,
      availableSource: v.available.source,
      availableEffective: deepClone(v.available.effective),
      billing: deepClone(v.evaluation.billing || {}),
      effectiveBilling: deepClone(v.evaluation.effective_billing || {}),
      ratings: deepClone(v.ratings.effective || {}),
      harnesses: deepClone(v.harnesses || {}),
      effectiveHarnesses: deepClone(v.effective_harnesses || v.harnesses || {}),
      stt: {...defaultSttValue(), ...(v.stt || {})},
    };
  }

  function resetDraftFromSnapshot() {
    if (!ctx.snapshot) return;
    ctx.draft = cloneDraftFromSnapshot(ctx.snapshot);
    ctx.dirty = false;
    ctx.dirtySections.clear();
    ctx.availableDirty = false;
    ctx.harnessesDirty = false;
    ctx.sttDirty = false;
    ctx.sttTomlDirty = false;
    ctx.sttApiKeyDraft = '';
    ctx.sttClearApiKey = false;
    ctx.sttTestResult = null;
    ctx.ratingsUpdates = {};
    ctx.workerTierOverrides.clear();
    ctx.fieldErrors = {};
    ctx.topError = '';
    ensureValidAvailableSelection();
    renderAll();
    if (typeof onHarnessesChanged === 'function') onHarnessesChanged();
  }

  function isHarnessEnabled(kind) {
    if (!ctx.draft) return true;
    if (Object.hasOwn(ctx.draft.harnesses, kind)) return ctx.draft.harnesses[kind] !== false;
    if (Object.hasOwn(ctx.draft.effectiveHarnesses, kind)) return ctx.draft.effectiveHarnesses[kind] !== false;
    return true;
  }

  function setHarnessEnabled(kind, enabled) {
    if (!ctx.draft) return;
    ctx.draft.harnesses[kind] = Boolean(enabled);
    ctx.draft.effectiveHarnesses[kind] = Boolean(enabled);
    ctx.harnessesDirty = true;
    markDirty('harnesses');
    renderHarnessesFallback();
    if (typeof onHarnessesChanged === 'function') onHarnessesChanged();
  }

  function markDirty(clearField) {
    ctx.dirty = true;
    const section = sectionForFieldKey(clearField);
    if (section) ctx.dirtySections.add(section);
    ctx.topError = '';
    if (clearField) delete ctx.fieldErrors[clearField];
    renderTabsChrome();
    renderSaveBar();
  }

  function ensureValidAvailableSelection() {
    if (!ctx.snapshot) return;
    const modes = ctx.view.scope === 'coders' ? ['herdr', 'native', 'core'] : ['herdr', 'native'];
    if (!modes.includes(ctx.view.mode)) ctx.view.mode = 'herdr';
    const catMode = ctx.view.mode === 'core' ? 'herdr' : ctx.view.mode;
    const harnesses = catMode === 'native'
      ? (ctx.snapshot.catalog.native_harnesses || [])
      : (ctx.snapshot.catalog.herdr_harnesses || []);
    const valid = harnesses.map(h => h.value);
    if (!valid.includes(ctx.view.harness)) {
      ctx.view.harness = valid[0] || '';
    }
  }

  function previewAvailable() {
    if (!ctx.draft) return null;
    if (!ctx.availableDirty && ctx.draft.available === null) {
      return ctx.draft.availableEffective;
    }
    return mergeAvailablePreview(ctx.draft.availableEffective, ctx.draft.available);
  }

  function effectiveAllowlist(mode, harness) {
    const avail = previewAvailable();
    if (!avail) return null;
    const direct = avail[mode]?.[harness];
    if (Array.isArray(direct)) return direct;
    if (mode === 'native' && harness !== 'agy') {
      const fb = avail.herdr?.[harness];
      if (Array.isArray(fb)) return fb;
    }
    return null;
  }

  function localizeAvailableForEdit() {
    if (!ctx.draft) return {};
    if (ctx.draft.available === null) {
      ctx.draft.available = {};
    }
    ctx.availableDirty = true;
    return ctx.draft.available;
  }

  function toggleAvailableModels({scope, mode, harness, modelIds, enabled, discovered}) {
    const coderView = scope === 'coders';
    const preview = previewAvailable();
    const inheritedCoder = coderView ? (preview?.coders?.[mode]?.[harness] ?? null) : null;
    const roleAllow = !coderView ? effectiveAllowlist(mode, harness) : null;
    const avail = localizeAvailableForEdit();
    if (coderView) {
      if (!avail.coders) avail.coders = {};
      if (!avail.coders[mode]) avail.coders[mode] = {};
      let list;
      if (Array.isArray(avail.coders[mode][harness])) {
        list = [...avail.coders[mode][harness]];
      } else if (Array.isArray(inheritedCoder)) {
        list = [...inheritedCoder];
      } else {
        list = enabled ? [] : [...discovered];
      }
      for (const mid of modelIds) {
        if (enabled) {
          if (!list.includes(mid)) list.push(mid);
        } else {
          list = list.filter(x => x !== mid);
        }
      }
      avail.coders[mode][harness] = list;
    } else {
      if (!avail[mode]) avail[mode] = {};
      let list;
      if (Array.isArray(avail[mode][harness])) {
        list = [...avail[mode][harness]];
      } else if (Array.isArray(roleAllow)) {
        list = [...roleAllow];
      } else {
        list = [...discovered];
      }
      for (const mid of modelIds) {
        if (enabled) {
          if (!list.includes(mid)) list.push(mid);
        } else {
          list = list.filter(x => x !== mid);
        }
      }
      avail[mode][harness] = list;
    }
    markDirty('available');
  }

  function catalogModelsFor(harness, mode) {
    const cat = ctx.snapshot?.catalog;
    if (!cat) return [];
    const pool = mode === 'native' ? cat.native_models : cat.herdr_models;
    return deepClone(pool?.[harness] || []);
  }

  function filteredModelsForPicker(harness, mode, current) {
    const base = catalogModelsFor(harness, mode);
    const allow = effectiveAllowlist(mode, harness);
    let list;
    if (allow === null) {
      list = base;
    } else {
      const allowedSet = new Set(allow);
      const byVal = new Map(base.map(o => [o.value, o]));
      const seen = new Set();
      list = [];
      for (const opt of base) {
        if (allowedSet.has(opt.value) && !seen.has(opt.value)) {
          seen.add(opt.value);
          list.push(opt);
        }
      }
      for (const mid of allow) {
        if (!seen.has(mid)) {
          seen.add(mid);
          list.push(byVal.get(mid) || {value: mid, label: mid, detail: 'configured allowlist'});
        }
      }
    }
    const curr = String(current || '').trim();
    if (curr && !list.some(o => o.value === curr)) {
      list.unshift({value: curr, label: curr, detail: 'current'});
    }
    return {options: list, emptyRestricted: allow !== null && allow.length === 0};
  }

  function addCustomModelToCatalog(harness, modelId, mode) {
    const cat = ctx.snapshot?.catalog;
    if (!cat) return;
    const pool = mode === 'native' ? cat.native_models : cat.herdr_models;
    if (!pool[harness]) pool[harness] = [];
    if (!pool[harness].some(o => o.value === modelId)) {
      pool[harness].push({value: modelId, label: modelId, detail: 'custom', default_worker_tier: null});
    }
  }

  function reconcileBinding(binding, {allowEmptyModel = false, requireEffort = false} = {}) {
    const {options} = filteredModelsForPicker(binding.kind, 'herdr', null);
    if (!allowEmptyModel && options.length && !options.some(o => o.value === binding.model)) {
      binding.model = options[0].value;
    }
    const cat = ctx.snapshot?.catalog;
    if (!herdrEffortSeparate(binding.kind, binding.model, cat)) {
      binding.effort = null;
      return;
    }
    const allowed = allowedEffortsFor(binding.kind, binding.model, cat);
    const mustRequire = requireEffort || (binding.kind === 'agy' && binding.model === (cat?.flash_base || 'gemini-3-flash'));
    if (binding.effort && !allowed.includes(binding.effort)) {
      binding.effort = allowed[0] || null;
    } else if (mustRequire && !binding.effort && allowed.length) {
      binding.effort = allowed[0];
    }
  }

  function renderFieldError(fieldKey) {
    const msg = ctx.fieldErrors[fieldKey];
    if (!msg) return null;
    return el('p', {id: `err-${fieldKey.replace(/[^a-z0-9_-]/gi, '-')}`, className: 'field-error', role: 'alert', textContent: msg});
  }

  function renderBindingTriplet({title, fieldKey, binding, onChange, allowEmptyModel = false, requireEffort = false, hint = ''}) {
    const cat = ctx.snapshot.catalog;
    const harnesses = cat.herdr_harnesses || [];
    const {options: modelOpts, emptyRestricted} = filteredModelsForPicker(binding.kind, 'herdr', binding.model);
    const showEffort = herdrEffortSeparate(binding.kind, binding.model, cat);
    const efforts = allowedEffortsFor(binding.kind, binding.model, cat);
    const isFlashBase = binding.kind === 'agy' && binding.model === (cat.flash_base || 'gemini-3-flash');
    const mustEffort = requireEffort || isFlashBase;
    const errId = ctx.fieldErrors[fieldKey] ? `err-${fieldKey.replace(/[^a-z0-9_-]/gi, '-')}` : undefined;

    const harnessSelect = el('select', {'data-field-key': fieldKey, 'aria-label': `${title} harness`, 'aria-invalid': errId ? 'true' : undefined, 'aria-describedby': errId});
    for (const h of harnesses) {
      harnessSelect.append(el('option', {value: h.value, textContent: `${h.value} — ${h.label}`, selected: h.value === binding.kind}));
    }
    harnessSelect.value = binding.kind;
    harnessSelect.addEventListener('change', () => {
      binding.kind = harnessSelect.value;
      reconcileBinding(binding, {allowEmptyModel, requireEffort});
      markDirty(fieldKey);
      onChange();
    });

    const modelSelect = el('select', {'data-field-key': fieldKey, 'aria-label': `${title} model`, 'aria-invalid': errId ? 'true' : undefined, 'aria-describedby': errId});
    if (allowEmptyModel) {
      modelSelect.append(el('option', {value: '', textContent: '(harness default)', selected: !binding.model}));
    }
    for (const m of modelOpts) {
      const labelTxt = m.detail ? `${m.label} (${m.detail})` : m.label;
      modelSelect.append(el('option', {value: m.value, textContent: labelTxt, selected: m.value === binding.model}));
    }
    modelSelect.append(el('option', {value: CUSTOM_MODEL_SENTINEL, textContent: '+ Add custom model...'}));
    modelSelect.value = binding.model || '';

    const customWrap = el('div', {className: 'settings-custom-model', hidden: true});
    const customInput = el('input', {type: 'text', placeholder: `Custom ${binding.kind} model ID`, 'aria-label': `${title} custom model ID`});
    const customApply = el('button', {type: 'button', textContent: 'Apply'});
    const applyCustom = () => {
      const val = customInput.value.trim();
      if (!val) return;
      addCustomModelToCatalog(binding.kind, val, 'herdr');
      if (effectiveAllowlist('herdr', binding.kind) !== null) {
        const avail = localizeAvailableForEdit();
        if (!avail.herdr) avail.herdr = {};
        if (!Array.isArray(avail.herdr[binding.kind])) {
          avail.herdr[binding.kind] = [...(effectiveAllowlist('herdr', binding.kind) || [])];
        }
        if (!avail.herdr[binding.kind].includes(val)) avail.herdr[binding.kind].push(val);
      }
      binding.model = val;
      reconcileBinding(binding, {allowEmptyModel, requireEffort});
      markDirty(fieldKey);
      onChange();
    };
    customApply.addEventListener('click', applyCustom);
    customInput.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); applyCustom(); } });
    customWrap.append(customInput, customApply);

    modelSelect.addEventListener('change', () => {
      if (modelSelect.value === CUSTOM_MODEL_SENTINEL) {
        customWrap.hidden = false;
        customInput.focus();
        return;
      }
      customWrap.hidden = true;
      binding.model = modelSelect.value;
      reconcileBinding(binding, {allowEmptyModel, requireEffort});
      markDirty(fieldKey);
      onChange();
    });

    const row = el('div', {className: 'settings-binding-grid'}, [
      el('label', {}, ['Harness', harnessSelect]),
      el('label', {}, ['Model', modelSelect]),
    ]);

    if (showEffort && efforts.length) {
      const effortSelect = el('select', {'data-field-key': fieldKey, 'aria-label': `${title} effort`, 'aria-invalid': errId ? 'true' : undefined, 'aria-describedby': errId});
      if (!mustEffort) {
        effortSelect.append(el('option', {value: '', textContent: 'none (default)', selected: !binding.effort}));
      }
      for (const eff of efforts) {
        effortSelect.append(el('option', {value: eff, textContent: eff, selected: eff === binding.effort}));
      }
      effortSelect.value = binding.effort || (mustEffort ? efforts[0] : '');
      effortSelect.addEventListener('change', () => {
        binding.effort = effortSelect.value || null;
        markDirty(fieldKey);
        onChange();
      });
      row.append(el('label', {}, ['Effort', effortSelect]));
    }

    const fs = el('fieldset', {className: 'settings-group'}, [
      el('legend', {textContent: title}),
      row,
      customWrap,
    ]);
    if (emptyRestricted) {
      fs.append(el('p', {className: 'settings-hint warning', textContent: `No models enabled for ${binding.kind} in Available Models.`}));
    } else if (hint) {
      fs.append(el('p', {className: 'settings-hint', textContent: hint}));
    }
    const errEl = renderFieldError(fieldKey);
    if (errEl) fs.append(errEl);
    return fs;
  }

  function renderCheckbox(labelText, checked, hint, onToggle) {
    const input = el('input', {type: 'checkbox', checked});
    input.addEventListener('change', () => onToggle(input.checked));
    return el('div', {className: 'settings-toggle-item'}, [
      el('label', {className: 'check'}, [input, el('span', {textContent: labelText})]),
      hint ? el('small', {className: 'settings-hint', textContent: hint}) : null,
    ]);
  }

  function bindingSummaryText(binding) {
    if (!binding) return '(unset)';
    const parts = [binding.kind || '?', binding.model || '(harness default)'];
    if (binding.effort) parts.push(`effort: ${binding.effort}`);
    return parts.join(' · ');
  }

  function fieldErrorAttrs(fieldKey) {
    const errId = ctx.fieldErrors[fieldKey] ? `err-${fieldKey.replace(/[^a-z0-9_-]/gi, '-')}` : undefined;
    return {'data-field-key': fieldKey, 'aria-invalid': errId ? 'true' : undefined, 'aria-describedby': errId};
  }

  function renderAiHeadTab(panel) {
    if (!panel) return;
    const ah = ctx.draft.aihead;
    const statusSlot = $('#settings-aihead-status-slot') || ctx.aiheadStatusSlot;
    if (statusSlot) ctx.aiheadStatusSlot = statusSlot;
    panel.replaceChildren();

    if (statusSlot) panel.append(statusSlot);

    const autonomySelect = el('select', {'aria-label': 'AiHead autonomy policy', ...fieldErrorAttrs('aihead.autonomy')});
    for (const [val, lbl] of [['routine', 'routine — proceed automatically on routine tasks'], ['ask', 'ask — ask before taking actions']]) {
      autonomySelect.append(el('option', {value: val, textContent: lbl, selected: ah.autonomy === val}));
    }
    autonomySelect.value = ah.autonomy;
    autonomySelect.addEventListener('change', () => {
      ah.autonomy = autonomySelect.value;
      markDirty('aihead.autonomy');
    });

    const profileSelect = el('select', {'aria-label': 'AiHead routing profile', ...fieldErrorAttrs('aihead.routing_profile')});
    for (const p of ctx.snapshot.catalog.routing_profiles || ['balanced', 'quality', 'fast', 'frugal']) {
      profileSelect.append(el('option', {value: p, textContent: `${p} — ${ROUTING_HINTS[p] || ''}`, selected: ah.routing_profile === p}));
    }
    profileSelect.value = ah.routing_profile;
    profileSelect.addEventListener('change', () => {
      ah.routing_profile = profileSelect.value;
      markDirty('aihead.routing_profile');
    });

    panel.append(
      el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: 'Behavior'}),
        el('div', {className: 'form-grid'}, [
          el('label', {}, ['Autonomy Policy', autonomySelect]),
          el('label', {}, ['Routing Profile', profileSelect]),
        ]),
        el('div', {className: 'settings-toggle-grid'}, [
          renderCheckbox('Enabled', ah.enabled, 'Enable AiHead discovery and auto-launch', v => { ah.enabled = v; markDirty('aihead.enabled'); }),
          renderCheckbox('Automode', ah.automode, 'Compose Ergo/Orchestration squads automatically from Available models', v => { ah.automode = v; markDirty('aihead.automode'); }),
          renderCheckbox('Brief Before Action', ah.brief_before_action, 'Present a brief before executing changes', v => { ah.brief_before_action = v; markDirty('aihead.brief_before_action'); }),
          renderCheckbox('Use Merge Requests', ah.use_merge_requests, 'Default to Merge Request delivery instead of direct merge', v => { ah.use_merge_requests = v; markDirty('aihead.use_merge_requests'); }),
        ]),
        renderFieldError('aihead.autonomy'),
        renderFieldError('aihead.routing_profile'),
      ]),
    );

    const modeSelect = el('select', {'aria-label': 'AiHead execution mode', ...fieldErrorAttrs('aihead.mode')});
    for (const [val, lbl] of [['', 'auto (unset)'], ['herdr', 'herdr — launch inside Herdr workspace'], ['cli', 'cli — direct CLI execution']]) {
      modeSelect.append(el('option', {value: val, textContent: lbl, selected: (ah.mode || '') === val}));
    }
    modeSelect.value = ah.mode || '';
    modeSelect.addEventListener('change', () => {
      ah.mode = modeSelect.value || null;
      markDirty('aihead.mode');
    });

    panel.append(
      renderBindingTriplet({
        title: 'Runtime defaults — Coordinator Binding',
        fieldKey: 'aihead.binding',
        binding: ah.binding,
        onChange: () => renderAiHeadTab(panel),
        hint: 'Primary harness, model, and effort used when launching AiHead.',
      }),
      el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: 'Runtime defaults — Launch behavior'}),
        el('div', {className: 'form-grid'}, [
          el('label', {}, ['Execution Mode', modeSelect]),
        ]),
        el('div', {className: 'settings-toggle-grid'}, [
          renderCheckbox('Split Pane', ah.split, 'Split Herdr screen when launching AiHead', v => { ah.split = v; markDirty('aihead.split'); }),
        ]),
        renderFieldError('aihead.mode'),
      ]),
    );

    const skipWarning = el('p', {
      className: 'field-error',
      hidden: !ah.dangerously_skip_permissions,
      textContent: 'Skip Permissions is enabled: harness CLIs will bypass interactive permission prompts.',
    });
    const advDetails = el('details', {className: 'settings-disclosure'}, [
      el('summary', {textContent: 'Advanced startup & safety'}),
      el('div', {className: 'settings-toggle-grid'}, [
        renderCheckbox('Close Foreign Tabs', ah.close_foreign_tabs, 'Close unrelated tabs when AiHead starts', v => { ah.close_foreign_tabs = v; markDirty('aihead.close_foreign_tabs'); }),
        renderCheckbox('Skip Permissions', ah.dangerously_skip_permissions, 'Pass permission-skip flag to the harness CLI', v => { ah.dangerously_skip_permissions = v; skipWarning.hidden = !v; markDirty('aihead.dangerously_skip_permissions'); }),
      ]),
      skipWarning,
    ]);
    panel.append(advDetails);
  }

  function renderDelegationTab(panel) {
    if (!panel) return;
    panel.replaceChildren();
    panel.append(
      renderBindingTriplet({
        title: 'Direct delegation default (simple jobs)',
        fieldKey: 'delegation',
        binding: ctx.draft.delegation,
        allowEmptyModel: true,
        onChange: () => renderDelegationTab(panel),
        hint: 'Default harness and optional model for direct single-worker delegation.',
      }),
    );
  }

  function renderErgoTab(panel) {
    if (!panel) return;
    const ergo = ctx.draft.ergo;
    panel.replaceChildren();

    const modeSelect = el('select', {'aria-label': 'Ergo coordinator mode', ...fieldErrorAttrs('ergo.coordinator')});
    modeSelect.append(
      el('option', {value: 'scout', textContent: 'Same as Scout (inherit Scout binding)', selected: !ergo.custom_coordinator}),
      el('option', {value: 'custom', textContent: 'Custom (dedicated Ergo coordinator binding)', selected: ergo.custom_coordinator}),
    );
    modeSelect.value = ergo.custom_coordinator ? 'custom' : 'scout';
    modeSelect.addEventListener('change', () => {
      ergo.custom_coordinator = modeSelect.value === 'custom';
      if (ergo.custom_coordinator && !ergo.coordinator.model) {
        ergo.coordinator = deepClone(ergo.scout);
      }
      markDirty('ergo.coordinator');
      renderErgoTab(panel);
    });

    const coordCard = el('fieldset', {className: 'settings-group'}, [
      el('legend', {textContent: 'Ergo Coordinator'}),
      el('label', {}, ['Coordinator Mode', modeSelect]),
    ]);
    if (ergo.custom_coordinator) {
      coordCard.append(
        renderBindingTriplet({
          title: 'Custom Coordinator Binding',
          fieldKey: 'ergo.coordinator',
          binding: ergo.coordinator,
          onChange: () => renderErgoTab(panel),
        }),
      );
    } else {
      coordCard.append(el('p', {className: 'settings-hint', textContent: `Inherits Scout: ${bindingSummaryText(ergo.scout)}`}));
    }
    panel.append(coordCard);

    const rolesGroup = el('fieldset', {className: 'settings-group'}, [
      el('legend', {textContent: 'Fixed pipeline roles'}),
    ]);
    for (const [role, title] of [['scout', 'Scout'], ['architect', 'Architect'], ['reviewer', 'Reviewer']]) {
      const hasError = Boolean(ctx.fieldErrors[`ergo.${role}`]);
      const details = el('details', {className: 'settings-role-disclosure', open: hasError || ctx.openErgoRoles.has(role)});
      details.addEventListener?.('toggle', () => {
        if (details.open) ctx.openErgoRoles.add(role);
        else ctx.openErgoRoles.delete(role);
      });
      details.append(
        el('summary', {textContent: `${title} — ${bindingSummaryText(ergo[role])}`}),
        renderBindingTriplet({
          title,
          fieldKey: `ergo.${role}`,
          binding: ergo[role],
          requireEffort: ergo[role].kind === 'agy' && ergo[role].model === ctx.snapshot.catalog.flash_base,
          onChange: () => {
            ctx.openErgoRoles.add(role);
            renderErgoTab(panel);
          },
        }),
      );
      rolesGroup.append(details);
    }
    panel.append(rolesGroup);

    const wmSelect = el('select', {'aria-label': 'Ergo dynamic worker mode', ...fieldErrorAttrs('ergo.worker_mode')});
    for (const m of ctx.snapshot.catalog.worker_modes || ['inherit', 'balanced', 'quality', 'fast', 'frugal']) {
      wmSelect.append(el('option', {value: m, textContent: `${m} — ${WORKER_MODE_HINTS[m] || ''}`, selected: ergo.worker_mode === m}));
    }
    wmSelect.value = ergo.worker_mode;
    wmSelect.addEventListener('change', () => {
      ergo.worker_mode = wmSelect.value;
      markDirty('ergo.worker_mode');
    });

    const jumpBtn = el('button', {type: 'button', textContent: 'Manage Models & Ratings'});
    jumpBtn.addEventListener('click', () => switchTab('models'));

    panel.append(
      el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: 'Dynamic Workers'}),
        el('label', {}, ['Worker Mode', wmSelect]),
        el('div', {className: 'settings-info-row'}, [
          el('span', {textContent: 'Worker Pool: Dynamic (Available models across enabled harnesses)'}),
          jumpBtn,
        ]),
        renderFieldError('ergo.worker_mode'),
        renderFieldError('ergo.squad'),
      ]),
    );
  }

  function renderOrchestrationTab(panel) {
    if (!panel) return;
    const orch = ctx.draft.orchestration;
    const cat = ctx.snapshot.catalog;
    panel.replaceChildren();

    const hostSelect = el('select', {'aria-label': 'Native orchestration harness', ...fieldErrorAttrs('orchestration.harness')});
    for (const h of cat.native_harnesses || []) {
      hostSelect.append(el('option', {value: h.value, textContent: `${h.value} — ${h.label}`, selected: h.value === orch.harness}));
    }
    hostSelect.value = orch.harness;
    hostSelect.addEventListener('change', () => {
      orch.harness = hostSelect.value;
      markDirty('orchestration.harness');
      renderOrchestrationTab(panel);
    });

    const hostGroup = el('fieldset', {className: 'settings-group'}, [
      el('legend', {textContent: 'Native Host'}),
      el('label', {}, ['Harness', hostSelect]),
    ]);

    if (orch.harness === 'agy') {
      const agySelect = el('select', {'aria-label': 'AGY native mode', ...fieldErrorAttrs('orchestration.agy_mode')});
      agySelect.append(
        el('option', {value: 'subagents', textContent: 'subagents — invoke_subagent (tier IDs: flash_lite, flash, pro)', selected: orch.agy_mode === 'subagents'}),
        el('option', {value: 'swarm', textContent: 'swarm — native swarm (exact agy models + shared board)', selected: orch.agy_mode === 'swarm'}),
      );
      agySelect.value = orch.agy_mode;
      agySelect.addEventListener('change', () => {
        orch.agy_mode = agySelect.value;
        markDirty('orchestration.agy_mode');
      });
      hostGroup.append(el('label', {}, ['AGY Mode', agySelect]));
    }
    hostGroup.append(renderFieldError('orchestration.harness') || '', renderFieldError('orchestration.agy_mode') || '');
    panel.append(hostGroup);

    const wmSelect = el('select', {'aria-label': 'Orchestration worker mode', ...fieldErrorAttrs('orchestration.worker_mode')});
    for (const m of cat.worker_modes || ['inherit', 'balanced', 'quality', 'fast', 'frugal']) {
      wmSelect.append(el('option', {value: m, textContent: `${m} — ${WORKER_MODE_HINTS[m] || ''}`, selected: orch.worker_mode === m}));
    }
    wmSelect.value = orch.worker_mode;
    wmSelect.addEventListener('change', () => {
      orch.worker_mode = wmSelect.value;
      markDirty('orchestration.worker_mode');
    });

    panel.append(
      el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: 'Dynamic Workers'}),
        el('label', {}, ['Worker Mode', wmSelect]),
        el('p', {className: 'settings-hint', textContent: `Worker Pool: Dynamic (${orch.harness} Available models only)`}),
        renderFieldError('orchestration.worker_mode'),
      ]),
    );

    const profile = orch.profiles?.[orch.harness] || {};
    const defaults = cat.default_orchestration_models?.[orch.harness] || {};
    const tbody = el('tbody');
    for (const role of ['scout', 'architect', 'reviewer']) {
      const model = profile[`${role}_model`] || defaults[role] || '(harness default)';
      const eff = profile[`${role}_effort`] || 'default';
      tbody.append(el('tr', {}, [
        el('td', {textContent: role.charAt(0).toUpperCase() + role.slice(1)}),
        el('td', {}, [el('code', {textContent: model})]),
        el('td', {textContent: eff}),
      ]));
    }
    panel.append(
      el('details', {className: 'settings-disclosure'}, [
        el('summary', {textContent: `Read-only active role profile ([orchestration.harnesses.${orch.harness}])`}),
        el('div', {className: 'table-wrap'}, [
          el('table', {'aria-label': 'Orchestration role profile'}, [
            el('thead', {}, [el('tr', {}, [el('th', {textContent: 'Role'}), el('th', {textContent: 'Model'}), el('th', {textContent: 'Effort'})])]),
            tbody,
          ]),
        ]),
        el('p', {className: 'settings-hint', textContent: 'Read-only preview. Per-harness profiles are preserved when switching native hosts and are not edited here.'}),
      ]),
    );
  }

  function renderCouncilTab(panel) {
    if (!panel) return;
    const council = ctx.draft.council;
    panel.replaceChildren();

    const enabledCount = council.members.filter(m => m.enabled).length;
    const membersWrap = el('fieldset', {className: 'settings-group'}, [
      el('legend', {textContent: `Council Roster (${enabledCount} enabled · minimum 2 required)`}),
    ]);

    if (enabledCount < 2) {
      membersWrap.append(el('p', {className: 'field-error', role: 'alert', textContent: 'Council requires at least 2 enabled members.'}));
    }

    council.members.forEach((member, idx) => {
      const hasError = Boolean(ctx.fieldErrors[`council.members.${idx}`]);
      const details = el('details', {
        className: 'settings-member-card settings-role-disclosure',
        open: hasError || ctx.openCouncilMembers.has(idx),
      });
      details.addEventListener?.('toggle', () => {
        if (details.open) ctx.openCouncilMembers.add(idx);
        else ctx.openCouncilMembers.delete(idx);
      });
      details.append(
        el('summary', {
          textContent: `${member.label || `council-${idx + 1}`} · ${member.enabled ? 'Enabled' : 'Disabled'} · ${bindingSummaryText(member)}`,
        }),
      );

      const labelInput = el('input', {
        type: 'text',
        value: member.label || `council-${idx + 1}`,
        'aria-label': `Council member ${idx + 1} label`,
      });
      labelInput.addEventListener('input', () => {
        member.label = labelInput.value;
        markDirty(`council.members.${idx}`);
      });

      const enabledInput = el('input', {type: 'checkbox', checked: Boolean(member.enabled)});
      enabledInput.addEventListener('change', () => {
        if (!enabledInput.checked && council.members.filter(m => m.enabled).length <= 2) {
          enabledInput.checked = true;
          ctx.fieldErrors['council.members'] = 'Council requires at least 2 enabled members.';
          ctx.openCouncilMembers.add(idx);
          renderCouncilTab(panel);
          return;
        }
        member.enabled = enabledInput.checked;
        delete ctx.fieldErrors['council.members'];
        ctx.openCouncilMembers.add(idx);
        markDirty(`council.members.${idx}`);
        renderCouncilTab(panel);
      });

      const canRemove = council.members.length > 2 && (!member.enabled || enabledCount > 2);
      const removeBtn = el('button', {
        type: 'button',
        className: 'danger',
        textContent: 'Remove',
        disabled: !canRemove,
        title: canRemove ? `Remove ${member.label}` : 'At least 2 enabled members are required',
      });
      removeBtn.addEventListener('click', () => {
        if (!canRemove) return;
        council.members.splice(idx, 1);
        ctx.openCouncilMembers.clear();
        markDirty('council.members');
        renderCouncilTab(panel);
      });

      const header = el('div', {className: 'settings-member-head'}, [
        el('label', {className: 'settings-member-label'}, ['Identity', labelInput]),
        el('label', {className: 'check'}, [enabledInput, el('span', {textContent: 'Enabled'})]),
        removeBtn,
      ]);

      details.append(
        header,
        !canRemove ? el('small', {className: 'settings-hint', textContent: 'Remove is disabled because at least 2 enabled members are required.'}) : null,
        renderBindingTriplet({
          title: `${member.label || `council-${idx + 1}`} Binding`,
          fieldKey: `council.members.${idx}`,
          binding: member,
          onChange: () => {
            ctx.openCouncilMembers.add(idx);
            renderCouncilTab(panel);
          },
        }),
      );
      membersWrap.append(details);
    });

    const addBtn = el('button', {type: 'button', textContent: '+ Add Council Member'});
    addBtn.addEventListener('click', () => {
      const existingLabels = new Set(council.members.map(m => String(m.label || '').toLowerCase()));
      let num = council.members.length + 1;
      while (existingLabels.has(`council-${num}`)) num += 1;
      const base = council.members.at(-1) || council.coordinator;
      council.members.push({
        label: `council-${num}`,
        description: `Council Member ${num}`,
        kind: base.kind,
        model: base.model,
        effort: base.effort,
        enabled: true,
        order: council.members.length,
      });
      ctx.openCouncilMembers.add(council.members.length - 1);
      markDirty('council.members');
      renderCouncilTab(panel);
    });

    membersWrap.append(el('div', {className: 'button-row'}, [addBtn]), renderFieldError('council.members') || '');
    panel.append(membersWrap);

    panel.append(
      renderBindingTriplet({
        title: 'Council Coordinator',
        fieldKey: 'council.coordinator',
        binding: council.coordinator,
        onChange: () => renderCouncilTab(panel),
      }),
      renderBindingTriplet({
        title: 'Council Scout',
        fieldKey: 'council.scout',
        binding: council.scout,
        onChange: () => renderCouncilTab(panel),
      }),
    );
  }

  function renderHerdrMasterTab(panel) {
    if (!panel) return;
    const hm = ctx.draft.herdr_master;
    panel.replaceChildren();

    const modeSelect = el('select', {'aria-label': 'Master coordinator override mode', ...fieldErrorAttrs('herdr_master.coordinator')});
    modeSelect.append(
      el('option', {value: 'default', textContent: 'Default (inherit Scout)', selected: !hm.custom_coordinator}),
      el('option', {value: 'custom', textContent: 'Custom (persist explicit [master_coordinator])', selected: hm.custom_coordinator}),
    );
    modeSelect.value = hm.custom_coordinator ? 'custom' : 'default';
    modeSelect.addEventListener('change', () => {
      hm.custom_coordinator = modeSelect.value === 'custom';
      if (!hm.custom_coordinator) {
        hm.coordinator = deepClone(ctx.draft.ergo.scout);
      }
      markDirty('herdr_master.coordinator');
      renderHerdrMasterTab(panel);
    });

    panel.append(
      el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: 'Master Coordinator'}),
        el('label', {}, ['Override Mode', modeSelect]),
        !hm.custom_coordinator
          ? el('p', {className: 'settings-hint', textContent: `Inherited from Scout (read-only): ${bindingSummaryText(ctx.draft.ergo.scout)}. Choose Custom to edit.`})
          : el('p', {className: 'settings-hint', textContent: 'Persists an explicit [master_coordinator] override.'}),
      ]),
    );

    if (hm.custom_coordinator) {
      panel.append(
        renderBindingTriplet({
          title: 'Custom Master Coordinator Binding',
          fieldKey: 'herdr_master.coordinator',
          binding: hm.coordinator,
          onChange: () => renderHerdrMasterTab(panel),
        }),
      );
    }
  }

  async function refreshCoderPreview() {
    if (ctx.view.scope !== 'coders' || !ctx.view.harness || !ctx.draft) {
      ctx.coderPreview = null;
      return;
    }
    const reqId = ++ctx.coderPreviewReq;
    try {
      const res = await api('/api/settings/coder-scope-preview', 'POST', {
        mode: ctx.view.mode,
        harness: ctx.view.harness,
        available: previewAvailable(),
        harnesses: ctx.draft.effectiveHarnesses,
        agy_mode: ctx.draft.orchestration.agy_mode,
      });
      if (reqId !== ctx.coderPreviewReq) return;
      ctx.coderPreview = res;
      const box = $('#settings-coder-diagnostics');
      if (box) renderCoderDiagnostics(box);
    } catch {
      /* Keep last preview if transient error occurs. */
    }
  }

  function renderCoderDiagnostics(container) {
    if (!container) return;
    container.replaceChildren();
    const p = ctx.coderPreview;
    const fmt = list => (list === null || list === undefined ? 'inherit' : list.length ? list.join(', ') : 'empty ([])');
    const sourceText = ctx.availableDirty || ctx.draft.available !== null
      ? 'project file'
      : (ctx.draft.availableSource || 'none');
    const grid = el('dl', {className: 'settings-diag-list'}, [
      el('dt', {textContent: 'Source'}), el('dd', {textContent: sourceText}),
      el('dt', {textContent: 'Saved key'}), el('dd', {textContent: p ? fmt(p.saved_key) : 'Loading...'}),
      el('dt', {textContent: 'Effective'}), el('dd', {textContent: p ? fmt(p.effective) : 'Loading...'}),
      el('dt', {textContent: 'Advisory'}), el('dd', {className: p?.advisories?.length ? 'warning' : '', textContent: p ? (p.advisories.join('; ') || 'none') : '—'}),
    ]);
    const resetBtn = el('button', {
      type: 'button',
      textContent: 'Reset coder key (inherit)',
      disabled: !p || p.saved_key === null,
    });
    resetBtn.addEventListener('click', () => {
      const avail = localizeAvailableForEdit();
      if (avail.coders?.[ctx.view.mode]) {
        delete avail.coders[ctx.view.mode][ctx.view.harness];
        if (!Object.keys(avail.coders[ctx.view.mode]).length) delete avail.coders[ctx.view.mode];
        if (!Object.keys(avail.coders).length) delete avail.coders;
      }
      if (!Object.keys(avail).length) ctx.draft.available = null;
      markDirty('available');
      renderAvailableTab($('#settings-panel-available'));
      refreshCoderPreview();
    });
    container.append(grid, el('div', {className: 'button-row'}, [resetBtn]));
  }

  function openRatingInspector(harness, modelId, rating) {
    const dialog = $('#rating-inspector-dialog');
    if (!dialog) return;
    const titleEl = $('#rating-inspector-title');
    if (titleEl) titleEl.textContent = `Model Rating — ${harness}:${modelId}`;
    const body = $('#rating-inspector-body');
    if (!body) return;
    body.replaceChildren();
    if (!rating) {
      body.append(
        el('p', {className: 'warning', textContent: 'Status: Unrated'}),
        el('p', {className: 'settings-hint', textContent: 'Click "Evaluate Unrated" in Available Models or choose a manual Worker Tier (T1/T2/T3).'}),
      );
    } else {
      const scores = [
        ['Intelligence', rating.intelligence],
        ['Coding', rating.coding],
        ['Agentic', rating.agentic],
        ['Speed', rating.speed],
        ['Cost Efficiency', rating.cost_efficiency],
        ['Context Handling', rating.context_handling],
      ];
      const scoreGrid = el('div', {className: 'rating-score-grid'});
      for (const [name, val] of scores) {
        scoreGrid.append(el('div', {className: 'rating-score-box'}, [
          el('small', {textContent: name}),
          el('strong', {textContent: `${val}/100`}),
        ]));
      }
      const tierSource = rating.worker_tier_override ? 'manual' : (rating.worker_tier == null ? 'derived' : 'auto');
      const meta = el('dl', {className: 'settings-diag-list'}, [
        el('dt', {textContent: 'Family'}), el('dd', {textContent: rating.family || '—'}),
        el('dt', {textContent: 'Billing Tier'}), el('dd', {textContent: rating.billing_tier || '—'}),
        el('dt', {textContent: 'Worker Tier'}), el('dd', {textContent: `T${rating.effective_worker_tier ?? rating.worker_tier ?? '?'} (${tierSource})`}),
        el('dt', {textContent: 'Context Window'}), el('dd', {textContent: rating.context_window_formatted || '—'}),
        el('dt', {textContent: 'Supported Efforts'}), el('dd', {textContent: rating.supported_efforts?.length ? rating.supported_efforts.join(', ') : 'fixed / none'}),
        el('dt', {textContent: 'Recommended Roles'}), el('dd', {textContent: rating.recommended_roles?.length ? rating.recommended_roles.join(', ') : '—'}),
        el('dt', {textContent: 'Source & Confidence'}), el('dd', {textContent: `${rating.source || '—'} · ${rating.confidence || '—'} · manual=${String(Boolean(rating.manual_override))}`}),
        el('dt', {textContent: 'Evaluated'}), el('dd', {textContent: rating.evaluated_at || '—'}),
      ]);
      body.append(scoreGrid, meta);
      if (rating.notes) body.append(el('p', {className: 'settings-hint', textContent: `Notes: ${rating.notes}`}));
    }
    dialog.showModal();
  }

  function isRefreshingAllModels() {
    return Boolean(ctx.refreshingAll);
  }

  function isRefreshingModels(harness) {
    if (harness) return ctx.refreshingHarnesses.has(harness);
    return ctx.refreshingAll || ctx.refreshingHarnesses.size > 0;
  }

  function formatRefreshedTime(epochSec) {
    if (!epochSec) return '';
    const date = new Date(Number(epochSec) * 1000);
    if (Number.isNaN(date.valueOf())) return '';
    return date.toLocaleTimeString();
  }

  async function refreshModels({harness = null, harnesses = null, all = false, includeDisabled = false} = {}) {
    const cleanHarness = typeof harness === 'string' ? harness.trim() : null;
    const cleanList = Array.isArray(harnesses)
      ? harnesses.map(h => String(h || '').trim()).filter(Boolean)
      : null;

    if (all) {
      if (ctx.refreshingAll || ctx.refreshingHarnesses.size > 0) return null;
      ctx.refreshingAll = true;
      ctx.modelRefreshStatus = 'Refreshing models for all enabled harnesses...';
    } else if (cleanHarness) {
      if (ctx.refreshingAll || ctx.refreshingHarnesses.has(cleanHarness)) return null;
      ctx.refreshingHarnesses.add(cleanHarness);
      ctx.modelRefreshStatus = `Refreshing ${cleanHarness} models...`;
    } else if (cleanList && cleanList.length) {
      if (ctx.refreshingAll || cleanList.some(h => ctx.refreshingHarnesses.has(h))) return null;
      for (const h of cleanList) ctx.refreshingHarnesses.add(h);
      ctx.modelRefreshStatus = `Refreshing models for ${cleanList.join(', ')}...`;
    } else {
      return null;
    }

    if (ctx.snapshot && ctx.draft) {
      const pAvail = $('#settings-panel-available');
      if (pAvail) renderAvailableTab(pAvail);
    }
    if (typeof onHarnessesChanged === 'function') onHarnessesChanged();

    const payload = all
      ? (includeDisabled ? {all: true, include_disabled: true} : {all: true})
      : cleanHarness
        ? {harness: cleanHarness}
        : {harnesses: cleanList};

    try {
      const res = await api('/api/settings/discover-models', 'POST', payload);
      const cat = ctx.snapshot?.catalog;
      const resultsMap = res?.results && typeof res.results === 'object' ? res.results : null;
      if (cat && resultsMap) {
        for (const [hKey, entry] of Object.entries(resultsMap)) {
          if (Array.isArray(entry?.herdr_models)) cat.herdr_models[hKey] = entry.herdr_models;
          if (Array.isArray(entry?.native_models) && entry.native_models.length) {
            cat.native_models[hKey] = entry.native_models;
          }
          if (entry?.refreshed_at) ctx.modelRefreshedByHarness[hKey] = entry.refreshed_at;
        }
      } else if (cat && cleanHarness) {
        if (Array.isArray(res?.herdr_models)) cat.herdr_models[cleanHarness] = res.herdr_models;
        if (Array.isArray(res?.native_models) && res.native_models.length) {
          cat.native_models[cleanHarness] = res.native_models;
        }
      }

      const nowTs = res?.refreshed_at || Math.floor(Date.now() / 1000);
      ctx.modelRefreshAt = nowTs;
      if (cleanHarness && !ctx.modelRefreshedByHarness[cleanHarness]) {
        ctx.modelRefreshedByHarness[cleanHarness] = nowTs;
      }

      let summary = '';
      if (cleanHarness) {
        const entry = resultsMap?.[cleanHarness];
        const liveCount = entry?.live_count ?? res?.live_count ?? 0;
        const st = entry?.status || (liveCount > 0 ? 'ok' : 'catalog_fallback');
        if (st === 'error') {
          summary = `Refresh failed for ${cleanHarness}: ${entry?.error || 'probe error'}.`;
        } else if (st === 'catalog_fallback') {
          summary = `Refreshed ${cleanHarness}: catalog fallback (0 live models).`;
        } else {
          summary = `Refreshed ${cleanHarness}: ${liveCount} live model(s).`;
        }
      } else {
        const entries = Object.entries(resultsMap || {});
        const totalLive = res?.total_live_count ?? entries.reduce((sum, [, e]) => sum + (e?.live_count || 0), 0);
        const fallbackCount = entries.filter(([, e]) => e?.status === 'catalog_fallback').length;
        const errorCount = entries.filter(([, e]) => e?.status === 'error').length;
        const extra = [];
        if (fallbackCount) extra.push(`${fallbackCount} catalog fallback`);
        if (errorCount) extra.push(`${errorCount} error(s)`);
        summary = `Refreshed ${entries.length} harness(es): ${totalLive} live model(s)${extra.length ? ` (${extra.join(', ')})` : ''}.`;
      }

      ctx.modelRefreshStatus = summary;
      notice(summary);
      if (typeof onModelsRefreshed === 'function') await onModelsRefreshed(res);
      return res;
    } catch (err) {
      ctx.modelRefreshStatus = err.message || 'Model refresh failed.';
      notice(ctx.modelRefreshStatus);
      return null;
    } finally {
      if (all) {
        ctx.refreshingAll = false;
      } else if (cleanHarness) {
        ctx.refreshingHarnesses.delete(cleanHarness);
      } else if (cleanList) {
        for (const h of cleanList) ctx.refreshingHarnesses.delete(h);
      }
      if (ctx.snapshot && ctx.draft) renderAll();
      if (typeof onHarnessesChanged === 'function') onHarnessesChanged();
    }
  }

  function renderAvailableTab(panel) {
    if (!panel) return;
    ensureValidAvailableSelection();
    const cat = ctx.snapshot.catalog;
    const {scope, mode, harness, search} = ctx.view;
    const coderView = scope === 'coders';
    const catMode = mode === 'core' ? 'herdr' : mode;
    panel.replaceChildren();

    // Filter Toolbar
    const scopeSelect = el('select', {'aria-label': 'Allowlist scope'});
    scopeSelect.append(
      el('option', {value: 'roles', textContent: 'Roles (role allowlists)', selected: scope === 'roles'}),
      el('option', {value: 'coders', textContent: 'Coders (automatic coder keys)', selected: scope === 'coders'}),
    );
    scopeSelect.value = scope;
    scopeSelect.addEventListener('change', () => {
      ctx.view.scope = scopeSelect.value;
      ensureValidAvailableSelection();
      renderAvailableTab(panel);
      refreshCoderPreview();
    });

    const modeSelect = el('select', {'aria-label': 'Allowlist mode'});
    const modeOpts = [['herdr', 'herdr'], ['native', 'native']];
    if (coderView) modeOpts.push(['core', 'core']);
    for (const [val, lbl] of modeOpts) {
      modeSelect.append(el('option', {value: val, textContent: lbl, selected: mode === val}));
    }
    modeSelect.value = mode;
    modeSelect.addEventListener('change', () => {
      ctx.view.mode = modeSelect.value;
      ensureValidAvailableSelection();
      renderAvailableTab(panel);
      refreshCoderPreview();
    });

    const harnesses = catMode === 'native' ? (cat.native_harnesses || []) : (cat.herdr_harnesses || []);
    const harnessSelect = el('select', {'aria-label': 'Allowlist harness'});
    for (const h of harnesses) {
      harnessSelect.append(el('option', {value: h.value, textContent: `${h.value} — ${h.label}`, selected: h.value === harness}));
    }
    harnessSelect.value = harness;
    harnessSelect.addEventListener('change', () => {
      ctx.view.harness = harnessSelect.value;
      renderAvailableTab(panel);
      refreshCoderPreview();
    });

    const currentBilling = ctx.draft.billing[harness] || ctx.draft.effectiveBilling[harness] || 'api';
    const billingSelect = el('select', {'aria-label': `Billing tier for ${harness}`});
    for (const tier of cat.billing_tiers || ['api', 'subscription', 'free']) {
      billingSelect.append(el('option', {value: tier, textContent: BILLING_LABELS[tier] || tier, selected: currentBilling === tier}));
    }
    billingSelect.value = currentBilling;
    billingSelect.addEventListener('change', () => {
      ctx.draft.billing[harness] = billingSelect.value;
      ctx.draft.effectiveBilling[harness] = billingSelect.value;
      markDirty('evaluation.billing');
    });

    const harnessBusy = ctx.refreshingHarnesses.has(harness);
    const anyBusy = ctx.refreshingAll || ctx.refreshingHarnesses.size > 0;
    const refreshHarnessBtn = el('button', {
      type: 'button',
      id: 'settings-refresh-harness-models',
      textContent: harnessBusy ? 'Refreshing...' : `Refresh ${harness || 'Harness'} Models`,
      'aria-label': harness ? `Refresh models for ${harness}` : 'Refresh harness models',
      'aria-busy': harnessBusy ? 'true' : undefined,
      disabled: !harness || harnessBusy || ctx.refreshingAll,
    });
    refreshHarnessBtn.addEventListener('click', () => {
      if (harness) refreshModels({harness});
    });

    const refreshAllBtn = el('button', {
      type: 'button',
      id: 'settings-refresh-all-models',
      textContent: ctx.refreshingAll ? 'Refreshing...' : 'Refresh All Models',
      'aria-label': 'Refresh models for all enabled harnesses',
      'aria-busy': ctx.refreshingAll ? 'true' : undefined,
      disabled: anyBusy,
    });
    refreshAllBtn.addEventListener('click', () => {
      refreshModels({all: true});
    });

    const lastTs = ctx.modelRefreshedByHarness[harness] || ctx.modelRefreshAt;
    const tsText = formatRefreshedTime(lastTs);
    const statusParts = [];
    if (ctx.modelRefreshStatus) statusParts.push(ctx.modelRefreshStatus);
    if (tsText) statusParts.push(`Last refreshed: ${tsText}`);
    const refreshStatusEl = el('p', {
      id: 'settings-models-refresh-status',
      className: 'settings-hint settings-refresh-status',
      role: 'status',
      'aria-live': 'polite',
      textContent: statusParts.join(' · '),
    });

    const evaluateBtn = el('button', {type: 'button', textContent: ctx.evaluating ? 'Evaluating...' : 'Evaluate Unrated', disabled: ctx.evaluating});
    evaluateBtn.addEventListener('click', async () => {
      if (ctx.evaluating) return;
      ctx.evaluating = true;
      renderAvailableTab(panel);
      try {
        const res = await api('/api/settings/evaluate-models', 'POST', {
          available: previewAvailable(),
          evaluation: {billing: ctx.draft.billing},
          ratings_updates: ctx.ratingsUpdates,
        });
        const evaluated = res.evaluated || {};
        for (const [hKey, mMap] of Object.entries(evaluated)) {
          if (!ctx.draft.ratings[hKey]) ctx.draft.ratings[hKey] = {};
          if (!ctx.ratingsUpdates[hKey]) ctx.ratingsUpdates[hKey] = {};
          for (const [mid, rObj] of Object.entries(mMap)) {
            ctx.draft.ratings[hKey][mid] = rObj;
            ctx.ratingsUpdates[hKey][mid] = rObj;
          }
        }
        if (res.evaluated_count > 0) {
          markDirty('ratings');
          notice(`Evaluated ${res.evaluated_count} model(s) (${res.skipped_count} skipped, ${res.unresolved_count} unresolved). Staged — click Save all settings changes to persist.`);
        } else {
          notice(`No new ratings resolved (${res.skipped_count} already rated, ${res.unresolved_count} unresolved).`);
        }
      } catch (err) {
        notice(err.message);
      } finally {
        ctx.evaluating = false;
        renderAvailableTab(panel);
      }
    });

    panel.append(
      el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: 'Allowlist filters (view only)'}),
        el('div', {className: 'settings-filter-grid'}, [
          el('label', {}, ['Scope', scopeSelect]),
          el('label', {}, ['Mode', modeSelect]),
          el('label', {}, ['Harness', harnessSelect]),
        ]),
      ]),
      el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: 'Ratings & tiers (staged in draft until saved)'}),
        el('div', {className: 'form-grid'}, [
          el('label', {}, [`Billing Tier (${harness})`, billingSelect]),
        ]),
        el('div', {className: 'button-row'}, [evaluateBtn]),
        el('p', {className: 'settings-hint', textContent: 'Evaluate Unrated and manual Worker Tier overrides are staged in your draft until you click Save all settings changes.'}),
      ]),
      el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: 'Catalog refresh (immediate host probe)'}),
        el('div', {className: 'button-row'}, [refreshHarnessBtn, refreshAllBtn]),
        refreshStatusEl,
      ]),
    );

    if (coderView) {
      const diagBox = el('div', {id: 'settings-coder-diagnostics'});
      renderCoderDiagnostics(diagBox);
      panel.append(el('details', {className: 'settings-disclosure'}, [
        el('summary', {textContent: 'Coder scope diagnostics'}),
        diagBox,
      ]));
    }

    // Build model list (catalog + saved ids)
    const models = catalogModelsFor(harness, catMode);
    const rawIds = models.map(m => String(m.value));
    const preview = previewAvailable();
    const savedCoder = coderView ? (preview?.coders?.[mode]?.[harness] ?? null) : null;
    const roleAllow = !coderView ? effectiveAllowlist(mode, harness) : null;
    const extraIds = coderView ? savedCoder : roleAllow;
    if (Array.isArray(extraIds)) {
      for (const mid of extraIds) {
        if (!rawIds.includes(mid)) {
          rawIds.push(mid);
          models.push({value: mid, label: mid, detail: coderView ? 'coder scope' : 'configured allowlist', default_worker_tier: null});
        }
      }
    }

    const enabledList = coderView ? savedCoder : roleAllow;
    const enabledSet = Array.isArray(enabledList) ? new Set(enabledList) : null;
    const allEnabled = coderView
      ? (rawIds.length > 0 && enabledSet !== null && rawIds.every(id => enabledSet.has(id)))
      : (enabledSet === null || (rawIds.length > 0 && rawIds.every(id => enabledSet.has(id))));

    const grouped = groupAvailableModels(models, harness, mode, cat);
    const query = search.trim().toLowerCase();
    const visibleGroups = query
      ? grouped.filter(g => g.label.toLowerCase().includes(query) || g.ids.some(id => id.toLowerCase().includes(query)))
      : grouped;

    const searchInput = el('input', {type: 'search', value: search, placeholder: 'Filter models...', 'aria-label': 'Filter models'});
    searchInput.addEventListener('input', () => {
      ctx.view.search = searchInput.value;
      renderAvailableTab(panel);
      const refocused = panel.querySelector('input[type="search"]');
      if (refocused) {
        refocused.focus();
        refocused.setSelectionRange(refocused.value.length, refocused.value.length);
      }
    });

    const allCb = el('input', {type: 'checkbox', checked: allEnabled});
    allCb.addEventListener('change', () => {
      const avail = localizeAvailableForEdit();
      if (coderView) {
        if (!avail.coders) avail.coders = {};
        if (!avail.coders[mode]) avail.coders[mode] = {};
        avail.coders[mode][harness] = allCb.checked ? [...rawIds] : [];
      } else {
        if (!avail[mode]) avail[mode] = {};
        avail[mode][harness] = allCb.checked ? [...rawIds] : [];
      }
      markDirty('available');
      renderAvailableTab(panel);
      if (coderView) refreshCoderPreview();
    });

    const scopeSummary = coderView
      ? (enabledSet === null ? 'Inheriting' : `${enabledSet.size} selected`)
      : (enabledSet === null ? 'Unrestricted (all enabled)' : `${enabledSet.size} of ${rawIds.length} enabled`);

    const tbody = el('tbody');
    if (!visibleGroups.length) {
      tbody.append(el('tr', {}, [el('td', {colSpan: 4, textContent: 'No matching models.'})]));
    } else {
      for (const group of visibleGroups) {
        const isChecked = coderView && enabledSet === null
          ? false
          : (enabledSet === null || group.ids.some(id => enabledSet.has(id)));
        let rating = null;
        let repId = group.ids[0];
        for (const mid of group.ids) {
          const found = ctx.draft.ratings?.[harness]?.[mid];
          if (found) { rating = found; repId = mid; break; }
        }

        const cb = el('input', {type: 'checkbox', checked: isChecked, 'aria-label': `Toggle ${group.label}`});
        cb.addEventListener('change', () => {
          toggleAvailableModels({
            scope,
            mode,
            harness,
            modelIds: group.ids,
            enabled: cb.checked,
            discovered: rawIds,
          });
          renderAvailableTab(panel);
          if (coderView) refreshCoderPreview();
        });

        const overrideKey = `${harness}::${repId}`;
        const pendingOverride = ctx.workerTierOverrides.get(overrideKey);
        const currentTierVal = pendingOverride
          ? String(pendingOverride.tier)
          : (rating?.worker_tier_override ? String(rating.effective_worker_tier ?? rating.worker_tier) : 'auto');

        const tierSelect = el('select', {'aria-label': `Worker tier for ${group.label}`, className: 'settings-tier-select'});
        tierSelect.append(
          el('option', {value: 'auto', textContent: 'Auto', selected: currentTierVal === 'auto'}),
          el('option', {value: '1', textContent: 'T1 Cheap/Fast', selected: currentTierVal === '1'}),
          el('option', {value: '2', textContent: 'T2 Everyday', selected: currentTierVal === '2'}),
          el('option', {value: '3', textContent: 'T3 Frontier', selected: currentTierVal === '3'}),
        );
        tierSelect.value = currentTierVal;
        tierSelect.addEventListener('change', () => {
          const val = tierSelect.value === 'auto' ? 'auto' : Number(tierSelect.value);
          if (val === 'auto' && !rating) {
            notice('Model is unrated; evaluate first or choose T1/T2/T3.');
            tierSelect.value = currentTierVal;
            return;
          }
          for (const mid of group.ids) {
            ctx.workerTierOverrides.set(`${harness}::${mid}`, {harness, model_id: mid, tier: val, mode: catMode});
          }
          markDirty('available.tiers');
          renderAvailableTab(panel);
        });

        const presetTier = group.items[0]?.default_worker_tier;
        const badgeText = rating
          ? `I:${rating.intelligence} C:${rating.coding} S:${rating.speed}`
          : (presetTier ? `T${presetTier} · unrated` : 'unrated');
        const inspectBtn = el('button', {type: 'button', textContent: 'Inspect', 'aria-label': `Inspect rating for ${group.label}`});
        inspectBtn.addEventListener('click', () => openRatingInspector(harness, repId, rating));

        const nameCell = el('td', {}, [
          el('code', {textContent: group.label}),
          group.ids.length > 1 ? el('span', {className: 'chip muted', textContent: `${group.ids.length} tiers`}) : null,
        ]);

        tbody.append(el('tr', {}, [
          el('td', {}, [cb]),
          nameCell,
          el('td', {}, [tierSelect]),
          el('td', {}, [
            el('div', {className: 'settings-rating-cell'}, [
              el('span', {className: `chip ${rating ? 'good' : 'muted'}`, textContent: badgeText}),
              inspectBtn,
            ]),
          ]),
        ]));
      }
    }

    const customInput = el('input', {type: 'text', placeholder: `Add custom model ID for ${harness} (${mode})`, 'aria-label': `Add custom model ID for ${harness}`});
    const customAddBtn = el('button', {type: 'button', textContent: '+ Add Custom Model'});
    const addCustomModel = () => {
      const val = customInput.value.trim();
      if (!val || !harness) return;
      addCustomModelToCatalog(harness, val, catMode);
      toggleAvailableModels({
        scope,
        mode,
        harness,
        modelIds: [val],
        enabled: true,
        discovered: rawIds,
      });
      customInput.value = '';
      renderAvailableTab(panel);
      if (coderView) refreshCoderPreview();
    };
    customAddBtn.addEventListener('click', addCustomModel);
    customInput.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); addCustomModel(); } });

    panel.append(
      el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: `Models — ${harness} (${scope} · ${mode})`}),
        el('div', {className: 'settings-models-toolbar'}, [
          el('label', {className: 'check'}, [allCb, el('span', {textContent: 'All'})]),
          el('span', {className: 'chip', textContent: scopeSummary}),
          searchInput,
        ]),
        el('div', {className: 'table-wrap'}, [
          el('table', {'aria-label': `Available models for ${harness}`}, [
            el('thead', {}, [el('tr', {}, [
              el('th', {scope: 'col', textContent: 'On'}),
              el('th', {scope: 'col', textContent: 'Model'}),
              el('th', {scope: 'col', textContent: 'Worker Tier'}),
              el('th', {scope: 'col', textContent: 'Rating'}),
            ])]),
            tbody,
          ]),
        ]),
        el('div', {className: 'settings-custom-model'}, [customInput, customAddBtn]),
      ]),
    );
  }

  function renderSttTab(panel) {
    if (!panel) return;
    const stt = ctx.draft.stt;
    panel.replaceChildren();

    const markSttToml = field => {
      ctx.sttDirty = true;
      ctx.sttTomlDirty = true;
      markDirty(field);
    };

    const providerSelect = el('select', {'aria-label': 'STT provider', ...fieldErrorAttrs('stt.provider')});
    for (const [val, lbl] of [
      ['auto', 'auto — infer from URI (tcp:// -> Wyoming, http(s):// -> OpenAI)'],
      ['wyoming', 'wyoming — Local Wyoming Whisper TCP (tcp://)'],
      ['openai', 'openai — OpenAI-compatible HTTP(S) (/v1/audio/transcriptions)'],
    ]) {
      providerSelect.append(el('option', {value: val, textContent: lbl, selected: stt.provider === val}));
    }
    providerSelect.value = stt.provider;
    providerSelect.addEventListener('change', () => {
      stt.provider = providerSelect.value;
      markSttToml('stt.provider');
      renderSttTab(panel);
    });

    const uriInput = el('input', {
      type: 'text',
      value: stt.uri || '',
      placeholder: 'tcp://127.0.0.1:10300 or https://api.openai.com/v1',
      'aria-label': 'STT endpoint URI',
      ...fieldErrorAttrs('stt.uri'),
    });
    uriInput.addEventListener('input', () => {
      stt.uri = uriInput.value;
      markSttToml('stt.uri');
    });

    const modelInput = el('input', {
      type: 'text',
      value: stt.model || '',
      placeholder: 'whisper-1',
      'aria-label': 'STT model',
      ...fieldErrorAttrs('stt.model'),
    });
    modelInput.addEventListener('input', () => {
      stt.model = modelInput.value;
      markSttToml('stt.model');
    });

    const langInput = el('input', {
      type: 'text',
      value: stt.language || 'auto',
      placeholder: 'auto (or ISO code, e.g. el, en)',
      'aria-label': 'STT language',
      ...fieldErrorAttrs('stt.language'),
    });
    langInput.addEventListener('input', () => {
      stt.language = langInput.value;
      markSttToml('stt.language');
    });

    const allowedLangsInput = el('input', {
      type: 'text',
      value: Array.isArray(stt.allowed_languages) ? stt.allowed_languages.join(', ') : '',
      placeholder: 'Optional comma-separated codes (e.g. el, en)',
      'aria-label': 'STT allowed languages',
      ...fieldErrorAttrs('stt.allowed_languages'),
    });
    allowedLangsInput.addEventListener('input', () => {
      stt.allowed_languages = allowedLangsInput.value
        .split(',')
        .map(s => s.trim())
        .filter(Boolean);
      markSttToml('stt.allowed_languages');
    });

    const timeoutInput = el('input', {
      type: 'number',
      min: '1',
      max: '600',
      step: '1',
      value: String(stt.timeout_seconds ?? 60),
      'aria-label': 'STT timeout seconds',
      ...fieldErrorAttrs('stt.timeout_seconds'),
    });
    timeoutInput.addEventListener('input', () => {
      stt.timeout_seconds = Number(timeoutInput.value);
      markSttToml('stt.timeout_seconds');
    });

    const maxSecInput = el('input', {
      type: 'number',
      min: '1',
      max: '600',
      step: '1',
      value: String(stt.max_seconds ?? 120),
      'aria-label': 'STT max recording seconds',
      ...fieldErrorAttrs('stt.max_seconds'),
    });
    maxSecInput.addEventListener('input', () => {
      stt.max_seconds = Number(maxSecInput.value);
      markSttToml('stt.max_seconds');
    });

    const showOpenaiFields = stt.provider !== 'wyoming';
    const showWyomingFields = stt.provider !== 'openai';
    const timingHasError = Boolean(ctx.fieldErrors['stt.timeout_seconds'] || ctx.fieldErrors['stt.max_seconds']);

    const configGroup = el('fieldset', {className: 'settings-group'}, [
      el('legend', {textContent: 'Voice / Speech-to-Text ([stt])'}),
      el('div', {className: 'settings-toggle-grid'}, [
        renderCheckbox('Enable Voice Input (STT)', Boolean(stt.enabled), 'Show microphone button in Terminals composer (Alt+M)', v => {
          stt.enabled = v;
          markSttToml('stt.enabled');
        }),
        renderCheckbox('Auto-Send Transcript', Boolean(stt.auto_send), 'Send transcribed speech immediately instead of inserting at cursor', v => {
          stt.auto_send = v;
          markSttToml('stt.auto_send');
        }),
      ]),
      el('div', {className: 'form-grid stt-form-grid'}, [
        el('label', {className: 'wide'}, ['Provider', providerSelect]),
        el('label', {className: 'wide'}, ['Endpoint URI', uriInput]),
        showOpenaiFields ? el('label', {}, ['Model (OpenAI-compatible)', modelInput]) : null,
        el('label', {}, ['Language', langInput]),
        showWyomingFields ? el('label', {className: 'wide'}, ['Allowed Languages (Wyoming / ha-faster-whisper)', allowedLangsInput]) : null,
      ]),
      el('details', {className: 'settings-disclosure', open: timingHasError}, [
        el('summary', {textContent: 'Advanced timing'}),
        el('div', {className: 'form-grid stt-form-grid'}, [
          el('label', {}, ['Timeout (seconds)', timeoutInput]),
          el('label', {}, ['Max Recording (seconds)', maxSecInput]),
        ]),
      ]),
      stt.env_overrides?.length
        ? el('p', {
          className: 'settings-hint warning',
          textContent: `Environment overrides active for: ${stt.env_overrides.join(', ')} (AIHEAD_STT_*).`,
        })
        : null,
      renderFieldError('stt'),
      renderFieldError('stt.provider'),
      renderFieldError('stt.uri'),
      renderFieldError('stt.model'),
      renderFieldError('stt.language'),
      renderFieldError('stt.allowed_languages'),
      renderFieldError('stt.timeout_seconds'),
      renderFieldError('stt.max_seconds'),
    ]);
    panel.append(configGroup);

    // Write-only API key card
    const keySource = stt.api_key_source || 'none';
    const keyStatusText = keySource === 'env'
      ? 'Set via environment (AIHEAD_STT_API_KEY / STT_API_KEY)'
      : keySource === 'stored'
        ? 'Stored in stt_secrets.json (write-only, mode 0600)'
        : 'Not set';
    const keyChipClass = stt.api_key_set ? 'chip good' : 'chip muted';

    const apiKeyInput = el('input', {
      type: 'password',
      value: ctx.sttApiKeyDraft,
      autocomplete: 'new-password',
      placeholder: 'Paste API key (write-only; never written to .herdr-master.toml)',
      'aria-label': 'STT API key',
    });
    apiKeyInput.addEventListener('input', () => {
      ctx.sttApiKeyDraft = apiKeyInput.value;
      if (ctx.sttApiKeyDraft.trim()) {
        ctx.sttClearApiKey = false;
        ctx.sttDirty = true;
        markDirty('stt.api_key');
      }
    });

    const stageSetBtn = el('button', {type: 'button', textContent: 'Set Key'});
    stageSetBtn.addEventListener('click', () => {
      if (!apiKeyInput.value.trim()) {
        notice('Enter an API key first.');
        return;
      }
      ctx.sttApiKeyDraft = apiKeyInput.value.trim();
      ctx.sttClearApiKey = false;
      ctx.sttDirty = true;
      markDirty('stt.api_key');
      renderSttTab(panel);
    });

    const stageClearBtn = el('button', {
      type: 'button',
      className: 'danger',
      textContent: 'Clear Stored Key',
      disabled: keySource !== 'stored' && !ctx.sttApiKeyDraft.trim(),
    });
    stageClearBtn.addEventListener('click', () => {
      ctx.sttApiKeyDraft = '';
      ctx.sttClearApiKey = true;
      ctx.sttDirty = true;
      markDirty('stt.api_key');
      renderSttTab(panel);
    });

    let pendingKeyNote = '';
    if (ctx.sttClearApiKey) {
      pendingKeyNote = 'Pending: stored API key will be cleared when you click Save all settings changes.';
    } else if (ctx.sttApiKeyDraft.trim()) {
      pendingKeyNote = 'Pending: new API key will be saved to stt_secrets.json when you click Save all settings changes.';
    }

    if (showOpenaiFields) {
      const secretGroup = el('fieldset', {className: 'settings-group'}, [
        el('legend', {textContent: 'API Key (OpenAI-compatible, write-only)'}),
        el('div', {className: 'settings-info-row'}, [
          el('span', {className: keyChipClass, textContent: `Status: ${keyStatusText}`}),
        ]),
        el('div', {className: 'settings-custom-model'}, [apiKeyInput, stageSetBtn, stageClearBtn]),
        el('p', {
          className: 'settings-hint',
          textContent: 'API keys are never stored in .herdr-master.toml and never sent back to the browser. Environment variables take precedence over stt_secrets.json.',
        }),
        pendingKeyNote ? el('p', {className: 'settings-hint warning', textContent: pendingKeyNote}) : null,
        renderFieldError('stt.api_key'),
      ]);
      panel.append(secretGroup);
    }

    // Connectivity test card
    const testBtn = el('button', {
      type: 'button',
      textContent: ctx.sttTesting ? 'Testing...' : 'Test Connection',
      disabled: ctx.sttTesting,
    });
    testBtn.addEventListener('click', async () => {
      if (ctx.sttTesting) return;
      ctx.sttTesting = true;
      ctx.sttTestResult = null;
      renderSttTab(panel);
      try {
        const testPayload = {
          provider: stt.provider,
          uri: stt.uri,
          model: stt.model,
          language: stt.language,
          allowed_languages: stt.allowed_languages,
          timeout_seconds: Number(stt.timeout_seconds) || 60,
          max_seconds: Number(stt.max_seconds) || 120,
        };
        if (ctx.sttClearApiKey) {
          testPayload.clear_api_key = true;
        } else if (ctx.sttApiKeyDraft.trim()) {
          testPayload.api_key = ctx.sttApiKeyDraft.trim();
        }
        ctx.sttTestResult = await api('/api/stt/test', 'POST', testPayload);
      } catch (err) {
        ctx.sttTestResult = {ok: false, message: err.message || 'Connection test failed.'};
      } finally {
        ctx.sttTesting = false;
        renderSttTab(panel);
      }
    });

    const testNodes = [
      el('legend', {textContent: 'Connectivity Test (immediate check)'}),
      el('p', {className: 'settings-hint', textContent: 'Tests current draft settings (including any staged API key) immediately without saving to disk.'}),
      el('div', {className: 'button-row'}, [testBtn]),
    ];
    if (ctx.sttTestResult) {
      const r = ctx.sttTestResult;
      const meta = [r.provider, r.latency_ms != null ? `${r.latency_ms} ms` : ''].filter(Boolean).join(' · ');
      testNodes.push(
        el('p', {
          className: r.ok ? 'stt-test-result ok' : 'stt-test-result err',
          role: 'status',
          textContent: `${r.ok ? 'OK' : 'Failed'}${meta ? ` (${meta})` : ''}: ${r.message || ''}`,
        }),
      );
    }
    panel.append(el('fieldset', {className: 'settings-group'}, testNodes));
  }

  function renderHarnessesFallback() {
    const box = $('#settings-harnesses-config-list');
    if (!box || !ctx.draft || !ctx.snapshot) return;
    box.replaceChildren();
    const harnesses = ctx.snapshot.catalog.herdr_harnesses || [];
    for (const h of harnesses) {
      const enabled = isHarnessEnabled(h.value);
      const cb = el('input', {type: 'checkbox', checked: enabled, 'aria-label': `Enable ${h.label} (${h.value})`});
      cb.addEventListener('change', () => setHarnessEnabled(h.value, cb.checked));
      box.append(el('label', {className: 'check settings-harness-chip'}, [
        cb,
        el('strong', {textContent: h.label}),
        el('code', {textContent: h.value}),
      ]));
    }
  }

  function focusErrorField(fieldKey) {
    const destInfo = targetForFieldKey(fieldKey);
    ctx.activeTab = destInfo.dest;
    if (destInfo.workflow) ctx.activeWorkflow = destInfo.workflow;
    if (destInfo.dest === 'workflows' && fieldKey.startsWith('ergo.')) {
      const role = fieldKey.split('.')[1];
      if (['scout', 'architect', 'reviewer'].includes(role)) ctx.openErgoRoles.add(role);
    }
    if (destInfo.dest === 'workflows' && fieldKey.startsWith('council.members.')) {
      const idx = Number(fieldKey.split('.')[2]);
      if (!Number.isNaN(idx)) ctx.openCouncilMembers.add(idx);
    }
    renderAll();
    const key = String(fieldKey ?? '');
    const candidates = typeof document.querySelectorAll === 'function'
      ? document.querySelectorAll('[data-field-key]')
      : [];
    const target = [...candidates].find(node => node.getAttribute?.('data-field-key') === key)
      || null;
    if (target) {
      let parent = target.parentElement;
      while (parent) {
        if (parent.tagName === 'DETAILS') parent.open = true;
        parent = parent.parentElement;
      }
      target.focus?.();
    }
  }

  function renderErrorSummary(errEl) {
    if (!errEl) return;
    if (!ctx.topError) {
      errEl.hidden = true;
      if (typeof errEl.replaceChildren === 'function') errEl.replaceChildren();
      else errEl.textContent = '';
      return;
    }
    errEl.hidden = false;
    if (typeof errEl.replaceChildren !== 'function') {
      errEl.textContent = ctx.topError;
      return;
    }
    const entries = Object.entries(ctx.fieldErrors || {});
    if (!entries.length) {
      errEl.replaceChildren(el('span', {textContent: ctx.topError}));
      return;
    }
    const list = el('ul', {className: 'settings-error-list'});
    for (const [key, message] of entries) {
      const linkBtn = el('button', {
        type: 'button',
        className: 'settings-error-link',
        textContent: `${key}: ${message}`,
      });
      linkBtn.addEventListener('click', () => focusErrorField(key));
      list.append(el('li', {}, [linkBtn]));
    }
    errEl.replaceChildren(
      el('strong', {textContent: ctx.topError}),
      list,
    );
  }

  function renderSaveBar() {
    const bar = $('#settings-save-bar');
    const pathEl = $('#settings-config-path');
    if (ctx.snapshot && pathEl) {
      const suffix = ctx.snapshot.config_exists ? '' : ' (will be created on save)';
      const inh = ctx.snapshot.inherited_paths?.length
        ? ` · inherits ${ctx.snapshot.inherited_paths.length} ancestor(s)`
        : '';
      pathEl.textContent = `Config: ${ctx.snapshot.config_path}${suffix}${inh}`;
      if (ctx.snapshot.inherited_paths?.length) {
        pathEl.title = `Inherited ancestors:\n${ctx.snapshot.inherited_paths.join('\n')}`;
      }
    }
    const sysNote = $('#settings-system-dirty-note');
    if (sysNote) {
      if (ctx.dirty && ctx.activeTab === 'system') {
        sysNote.hidden = false;
        const edited = [...ctx.dirtySections];
        const summary = edited.length ? `Edited: ${edited.join(', ')}.` : 'Unsaved settings edits pending.';
        const jumpBtn = el('button', {type: 'button', textContent: 'Review & save changes'});
        jumpBtn.addEventListener('click', () => {
          const targetTab = edited[0]?.toLowerCase() || 'aihead';
          switchTab(SETTINGS_TABS.some(t => t.id === targetTab) ? targetTab : 'aihead');
        });
        if (typeof sysNote.replaceChildren === 'function') {
          sysNote.replaceChildren(el('span', {textContent: `Unsaved settings draft — ${summary} `}), jumpBtn);
        } else {
          sysNote.textContent = `Unsaved settings draft — ${summary}`;
        }
      } else {
        sysNote.hidden = true;
      }
    }
    if (!bar) return;
    bar.hidden = ctx.activeTab === 'system';
    const chip = $('#settings-dirty-chip');
    const sectionsEl = $('#settings-dirty-sections');
    const saveBtn = $('#settings-save-btn');
    const resetBtn = $('#settings-reset-btn');
    const errEl = $('#settings-error-banner');
    const statusEl = $('#settings-save-status');

    if (chip) {
      chip.textContent = ctx.dirty ? 'Unsaved changes' : 'Saved';
      chip.className = `chip ${ctx.dirty ? 'working' : 'good'}`;
    }
    if (sectionsEl) {
      const edited = [...ctx.dirtySections];
      sectionsEl.hidden = !ctx.dirty || !edited.length;
      sectionsEl.textContent = edited.length ? `Edited: ${edited.join(', ')}` : '';
    }
    if (saveBtn) {
      saveBtn.disabled = !ctx.dirty || ctx.saving;
      saveBtn.textContent = ctx.saving ? 'Saving...' : 'Save all settings changes';
    }
    if (resetBtn) {
      resetBtn.disabled = !ctx.dirty || ctx.saving;
      resetBtn.textContent = 'Discard unsaved edits';
    }
    renderErrorSummary(errEl);
    if (statusEl) statusEl.textContent = ctx.statusText;
  }

  function renderTabsChrome() {
    const nav = $('#settings-tabs');
    if (nav && typeof nav.querySelectorAll === 'function') {
      for (const btn of nav.querySelectorAll('[data-settings-tab]')) {
        const active = btn.dataset.settingsTab === ctx.activeTab;
        if (active) btn.setAttribute('aria-current', 'page');
        else btn.removeAttribute?.('aria-current');
        const labelMatch = SETTINGS_TABS.find(t => t.id === btn.dataset.settingsTab);
        const dirty = labelMatch && ctx.dirtySections.has(labelMatch.label);
        btn.dataset.dirty = dirty ? 'true' : 'false';
        if (labelMatch) {
          if (dirty && typeof btn.replaceChildren === 'function') {
            btn.replaceChildren(
              el('span', {textContent: labelMatch.label}),
              el('span', {'aria-hidden': 'true', textContent: ' •'}),
              el('span', {className: 'sr-only', textContent: ' (unsaved)'}),
            );
          } else {
            btn.replaceChildren?.();
            btn.textContent = `${labelMatch.label}${dirty ? ' (unsaved)' : ''}`;
          }
        }
      }
    }
    for (const tab of SETTINGS_TABS) {
      const dest = $(`#settings-dest-${tab.id}`);
      if (dest) dest.hidden = tab.id !== ctx.activeTab;
    }

    const wfNav = $('#settings-workflow-selector');
    if (wfNav && typeof wfNav.querySelectorAll === 'function') {
      for (const btn of wfNav.querySelectorAll('[role="tab"]')) {
        const active = btn.dataset.workflowTab === ctx.activeWorkflow;
        btn.setAttribute('aria-selected', String(active));
        btn.tabIndex = active ? 0 : -1;
      }
    }
    for (const wf of WORKFLOW_SUBTABS) {
      const panel = $(`#settings-panel-${wf.id}`);
      if (panel) panel.hidden = wf.id !== ctx.activeWorkflow;
    }

    const sysNav = $('#settings-system-selector');
    if (sysNav && typeof sysNav.querySelectorAll === 'function') {
      for (const btn of sysNav.querySelectorAll('[role="tab"]')) {
        const active = btn.dataset.systemTab === ctx.activeSystemTab;
        btn.setAttribute('aria-selected', String(active));
        btn.tabIndex = active ? 0 : -1;
      }
    }
    for (const sys of SYSTEM_SUBTABS) {
      const panel = $(`#settings-panel-${sys.id}`);
      if (panel) panel.hidden = sys.id !== ctx.activeSystemTab;
    }
  }

  function renderAll() {
    renderTabsChrome();
    renderSaveBar();
    if (!ctx.draft || !ctx.snapshot) return;
    const pAi = $('#settings-panel-aihead');
    const pErgo = $('#settings-panel-ergo');
    const pOrch = $('#settings-panel-orchestration');
    const pCouncil = $('#settings-panel-council');
    const pMaster = $('#settings-panel-herdr-master');
    const pDeleg = $('#settings-panel-delegation');
    const pAvail = $('#settings-panel-available');
    const pStt = $('#settings-panel-stt');
    if (pAi) renderAiHeadTab(pAi);
    if (pErgo) renderErgoTab(pErgo);
    if (pOrch) renderOrchestrationTab(pOrch);
    if (pCouncil) renderCouncilTab(pCouncil);
    if (pMaster) renderHerdrMasterTab(pMaster);
    if (pDeleg) renderDelegationTab(pDeleg);
    if (pAvail) renderAvailableTab(pAvail);
    if (pStt) renderSttTab(pStt);
    renderHarnessesFallback();
  }

  function switchTab(tabId) {
    const mapped = LEGACY_TAB_MAP[tabId];
    if (!mapped) return;
    ctx.activeTab = mapped.dest;
    if (mapped.workflow) ctx.activeWorkflow = mapped.workflow;
    if (mapped.system) ctx.activeSystemTab = mapped.system;
    renderTabsChrome();
    renderSaveBar();
    if (ctx.activeTab === 'models' && ctx.view.scope === 'coders') refreshCoderPreview();
  }

  const STT_TOML_FIELDS = [
    'enabled',
    'provider',
    'uri',
    'model',
    'language',
    'allowed_languages',
    'timeout_seconds',
    'max_seconds',
    'auto_send',
  ];

  function normalizedSttField(stt, field) {
    const value = stt?.[field];
    switch (field) {
      case 'enabled':
      case 'auto_send':
        return Boolean(value);
      case 'allowed_languages':
        return Array.isArray(value) ? value.map(String) : [];
      case 'timeout_seconds':
      case 'max_seconds':
        return Number(value);
      default:
        return value == null ? '' : String(value);
    }
  }

  function sttFieldChanged(draftStt, snapshotStt, field) {
    const next = normalizedSttField(draftStt, field);
    const prev = normalizedSttField(snapshotStt, field);
    if (Array.isArray(next) || Array.isArray(prev)) {
      return JSON.stringify(next) !== JSON.stringify(prev);
    }
    return next !== prev;
  }

  function buildSavePayload() {
    const values = {
      aihead: deepClone(ctx.draft.aihead),
      delegation: deepClone(ctx.draft.delegation),
      ergo: deepClone(ctx.draft.ergo),
      orchestration: {
        harness: ctx.draft.orchestration.harness,
        agy_mode: ctx.draft.orchestration.agy_mode,
        worker_mode: ctx.draft.orchestration.worker_mode,
      },
      council: deepClone(ctx.draft.council),
      herdr_master: deepClone(ctx.draft.herdr_master),
      evaluation: {billing: deepClone(ctx.draft.billing)},
    };
    if (ctx.harnessesDirty) {
      values.harnesses = deepClone(ctx.draft.harnesses);
    }
    if (ctx.availableDirty) {
      values.available = deepClone(ctx.draft.available);
    }
    if (Object.keys(ctx.ratingsUpdates).length) {
      values.ratings_updates = deepClone(ctx.ratingsUpdates);
    }
    if (ctx.workerTierOverrides.size) {
      values.worker_tier_overrides = [...ctx.workerTierOverrides.values()];
    }
    if (ctx.sttDirty && ctx.draft.stt) {
      const sttPayload = {};
      if (ctx.sttTomlDirty) {
        // Only send fields the user actually changed. The draft starts from the
        // effective config (ancestor TOML + AIHEAD_STT_* env), so echoing every
        // field would pin inherited values into the child .herdr-master.toml.
        const snapshotStt = {...defaultSttValue(), ...((ctx.snapshot?.values?.stt) || {})};
        for (const field of STT_TOML_FIELDS) {
          if (sttFieldChanged(ctx.draft.stt, snapshotStt, field)) {
            sttPayload[field] = normalizedSttField(ctx.draft.stt, field);
          }
        }
      }
      if (ctx.sttClearApiKey) {
        sttPayload.clear_api_key = true;
      } else if (ctx.sttApiKeyDraft.trim()) {
        sttPayload.api_key = ctx.sttApiKeyDraft.trim();
      }
      if (Object.keys(sttPayload).length) {
        values.stt = sttPayload;
      }
    }
    return {
      expected_revision: ctx.snapshot?.revision ?? '',
      values,
    };
  }

  async function save() {
    if (!ctx.draft || ctx.saving) return false;
    ctx.saving = true;
    ctx.topError = '';
    ctx.fieldErrors = {};
    ctx.statusText = 'Saving settings...';
    renderSaveBar();
    try {
      const updated = await api('/api/settings', 'PUT', buildSavePayload());
      ctx.snapshot = updated;
      ctx.draft = cloneDraftFromSnapshot(updated);
      ctx.dirty = false;
      ctx.dirtySections.clear();
      ctx.availableDirty = false;
      ctx.harnessesDirty = false;
      ctx.sttDirty = false;
      ctx.sttTomlDirty = false;
      ctx.sttApiKeyDraft = '';
      ctx.sttClearApiKey = false;
      ctx.ratingsUpdates = {};
      ctx.workerTierOverrides.clear();
      ctx.fieldErrors = {};
      ctx.topError = '';
      ctx.statusText = `Saved to ${updated.config_path}`;
      renderAll();
      notice('Settings saved.');
      if (typeof onHarnessesChanged === 'function') onHarnessesChanged();
      if (typeof onSaved === 'function') await onSaved(updated);
      return true;
    } catch (err) {
      ctx.topError = err.message || 'Failed to save settings.';
      ctx.fieldErrors = err.field_errors || {};
      ctx.statusText = 'Save failed — review errors below.';
      renderAll();
      $('#settings-error-banner')?.focus?.();
      return false;
    } finally {
      ctx.saving = false;
      renderSaveBar();
    }
  }

  async function load({force = false} = {}) {
    if (ctx.loaded && ctx.dirty && !force) return ctx.snapshot;
    ctx.statusText = 'Loading settings...';
    renderSaveBar();
    const snap = await api('/api/settings');
    ctx.snapshot = snap;
    ctx.draft = cloneDraftFromSnapshot(snap);
    ctx.modelRefreshedByHarness = {...(snap.catalog?.live_models_refreshed_at || {})};
    ctx.loaded = true;
    ctx.dirty = false;
    ctx.dirtySections.clear();
    ctx.availableDirty = false;
    ctx.harnessesDirty = false;
    ctx.sttDirty = false;
    ctx.sttTomlDirty = false;
    ctx.sttApiKeyDraft = '';
    ctx.sttClearApiKey = false;
    ctx.sttTestResult = null;
    ctx.ratingsUpdates = {};
    ctx.workerTierOverrides.clear();
    ctx.fieldErrors = {};
    ctx.topError = '';
    ctx.statusText = '';
    ensureValidAvailableSelection();
    renderAll();
    if (ctx.activeTab === 'models' && ctx.view.scope === 'coders') refreshCoderPreview();
    if (typeof onHarnessesChanged === 'function') onHarnessesChanged();
    return snap;
  }

  function initSubTablist(selector, tabs, getCurrent, setCurrent, prefix) {
    const tablist = $(selector);
    if (!tablist || tablist.children.length) return;
    for (const tab of tabs) {
      const btn = el('button', {
        type: 'button',
        id: `settings-subtab-${tab.id}`,
        role: 'tab',
        'aria-controls': `settings-panel-${tab.id}`,
        'aria-selected': String(tab.id === getCurrent()),
        [`data-${prefix}-tab`]: tab.id,
        textContent: tab.label,
      });
      btn.tabIndex = tab.id === getCurrent() ? 0 : -1;
      btn.addEventListener('click', () => {
        setCurrent(tab.id);
        renderTabsChrome();
      });
      tablist.append(btn);
    }
    tablist.addEventListener('keydown', e => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
      e.preventDefault();
      const idx = tabs.findIndex(t => t.id === getCurrent());
      let nextIdx = idx;
      if (e.key === 'ArrowRight') nextIdx = (idx + 1) % tabs.length;
      else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') nextIdx = 0;
      else if (e.key === 'End') nextIdx = tabs.length - 1;
      const nextId = tabs[nextIdx].id;
      setCurrent(nextId);
      renderTabsChrome();
      $(`#settings-subtab-${nextId}`)?.focus();
    });
  }

  function init() {
    const nav = $('#settings-tabs');
    if (nav && !nav.children.length) {
      for (const tab of SETTINGS_TABS) {
        const btn = el('button', {
          type: 'button',
          id: `settings-tab-${tab.id}`,
          'data-settings-tab': tab.id,
          'aria-current': tab.id === ctx.activeTab ? 'page' : undefined,
          textContent: tab.label,
        });
        btn.addEventListener('click', () => switchTab(tab.id));
        nav.append(btn);
      }
      nav.addEventListener('keydown', e => {
        if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(e.key)) return;
        e.preventDefault();
        const idx = SETTINGS_TABS.findIndex(t => t.id === ctx.activeTab);
        let nextIdx = idx;
        if (e.key === 'ArrowRight' || e.key === 'ArrowDown') nextIdx = (idx + 1) % SETTINGS_TABS.length;
        else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') nextIdx = (idx - 1 + SETTINGS_TABS.length) % SETTINGS_TABS.length;
        else if (e.key === 'Home') nextIdx = 0;
        else if (e.key === 'End') nextIdx = SETTINGS_TABS.length - 1;
        const nextId = SETTINGS_TABS[nextIdx].id;
        switchTab(nextId);
        $(`#settings-tab-${nextId}`)?.focus();
      });
    }

    initSubTablist(
      '#settings-workflow-selector',
      WORKFLOW_SUBTABS,
      () => ctx.activeWorkflow,
      id => { ctx.activeWorkflow = id; },
      'workflow',
    );
    initSubTablist(
      '#settings-system-selector',
      SYSTEM_SUBTABS,
      () => ctx.activeSystemTab,
      id => { ctx.activeSystemTab = id; },
      'system',
    );

    $('#settings-save-btn')?.addEventListener('click', () => { save(); });
    $('#settings-reset-btn')?.addEventListener('click', () => {
      resetDraftFromSnapshot();
      ctx.statusText = 'Discarded unsaved edits.';
      renderSaveBar();
    });
    $('#settings-reload-btn')?.addEventListener('click', async () => {
      if (ctx.dirty && typeof globalThis.confirm === 'function') {
        if (!globalThis.confirm('Discard unsaved settings edits and reload from disk?')) return;
      }
      try {
        await load({force: true});
        ctx.statusText = 'Reloaded from disk.';
        renderSaveBar();
      } catch (err) {
        notice(err.message);
      }
    });

    document.addEventListener('keydown', e => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
        const view = $('#view-settings');
        if (view && !view.hidden && ctx.dirty && !ctx.saving) {
          e.preventDefault();
          save();
        }
      }
    });

    renderTabsChrome();
    renderSaveBar();
  }

  return {
    init,
    load,
    save,
    switchTab,
    isDirty: () => ctx.dirty,
    isHarnessEnabled,
    setHarnessEnabled,
    refreshModels,
    isRefreshingModels,
    isRefreshingAllModels,
    toggleAvailableModels,
    buildSavePayload,
    getState: () => ctx,
  };
}
