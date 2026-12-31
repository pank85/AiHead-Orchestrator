import subprocess
from pathlib import Path


def test_center_markdown_uses_safe_nodes_and_links():
    source = (Path(__file__).parents[1] / 'src/herdr_master/cockpit/static/app.js').read_text()
    function = source[source.index('function renderCenterMarkdown('):source.index('function renderInbox()')]
    script = r'''
class Node {
  constructor(tag, value='') { this.tag=tag; this.value=value; this.children=[]; this.classList={add(){}}; }
  append(...nodes) { this.children.push(...nodes); }
  set textContent(value) { this.value=value; }
}
const document={createElement: tag => new Node(tag), createTextNode: value => new Node('#text',value)};
''' + function + r'''
const root=renderCenterMarkdown('# Heading\n\n<script>alert(1)</script> **bold** *em* `code`\n\nfirst line\nsecond line\n\n- one\n- two\n\n1. first\n\n```js\n<img onerror=alert(1)>\n```\n\n[good](https://example.com) [bad](javascript:alert)');
const nodes=[];function visit(n) { nodes.push(n); n.children.forEach(visit); } visit(root);
const assert=require('assert');
for(const tag of ['h1','strong','em','code','pre','ul','ol','li','a','br']) assert(nodes.some(n=>n.tag===tag), tag);
assert(!nodes.some(n=>['script','img'].includes(n.tag)));
assert(nodes.some(n=>n.value.includes('<script>')));
assert(nodes.some(n=>n.value.includes('javascript:')));
const link=nodes.find(n=>n.tag==='a');assert.equal(link.rel,'noopener noreferrer');assert.equal(link.target,'_blank');assert.equal(link.href,'https://example.com/');
'''
    subprocess.run(['node', '-e', script], check=True)


def test_plan_reader_scrolls_and_raw_previews_keep_formatting():
    styles = (Path(__file__).parents[1] / 'src/herdr_master/cockpit/static/styles.css').read_text()
    reader = styles[styles.index('.reader {'):styles.index('.reader.raw-preview')]
    assert 'max-height:' in reader
    assert 'overflow-y: auto' in reader
    raw = styles[styles.index('.reader.raw-preview'):]
    raw = raw[:raw.index('}')]
    assert 'white-space: pre-wrap' in raw
    assert 'monospace' in raw


def test_inbox_renders_delivery_error_and_retry_button():
    source = (Path(__file__).parents[1] / 'src/herdr_master/cockpit/static/app.js').read_text()
    start = source.index('function buildInboxReplyForm(')
    end = source.index("$('#inbox-filters').onclick=")
    snippet = source[start:end]
    helpers = source[
        source.index('const inboxReplyTimeoutMs'):source.index('const MACHINE_GET_PATHS')
    ]
    script = r'''
const assert = require('assert');
class Node {
  constructor(tag, value='') {
    this.tag = tag;
    this.value = value;
    this.textContent = value;
    this.className = '';
    this.children = [];
    this.attrs = {};
    this.classList = { add(c) { this.c = c; } };
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener() {}
}
const inboxList = new Node('div');
const document = {
  createElement: tag => new Node(tag),
  createTextNode: value => new Node('#text', value),
};
const $ = sel => (sel === '#inbox-list' ? inboxList : new Node('div'));
const text = (tag, content, cls='') => {
  const n = new Node(tag, content);
  n.className = cls;
  return n;
};
const pill = v => text('span', v, 'center-pill');
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;
const sourceName = i => i.source_name || 'AiHead';
const action = fn => fn;
const centerButton = (label, handler, cls='') => {
  const b = text('button', label, cls);
  b.onclick = handler;
  return b;
};
const sessionButton = () => text('button', 'Open Session');
const inboxOpenState = new Map();
const notices = [];
const notice = msg => notices.push(msg);
const apiCalls = [];
const api = async (url, method, body) => {
  apiCalls.push({ url, method, body });
  return { delivered: true };
};
const refreshInbox = async () => {};
const centers = {
  filter: 'pending',
  items: [
    {
      id: 'drop:q1',
      kind: 'question',
      status: 'pending',
      title: 'Deploy?',
      body: 'Ready?',
      reply: 'Ship it',
      source_terminal: 't78',
      delivery_status: 'failed',
      delivery_error: 'terminal busy',
    },
  ],
};
const apiTimeoutMs = 30000;
''' + helpers + snippet + r'''
(async () => {
  renderInbox();
  const nodes = [];
  function visit(n) { nodes.push(n); (n.children || []).forEach(visit); }
  visit(inboxList);
  const errBox = nodes.find(n => n.className === 'center-delivery-error');
  assert(errBox, 'Expected .center-delivery-error element');
  assert(
    errBox.children.some(c => String(c.textContent).includes('Delivery failed: terminal busy')),
    'Expected delivery error text'
  );
  const retryBtn = errBox.children.find(c => c.tag === 'button' && c.textContent === 'Retry');
  assert(retryBtn, 'Expected Retry button');
  await retryBtn.onclick();
  assert.deepStrictEqual(apiCalls, [
    { url: '/api/inbox/drop%3Aq1/reply', method: 'POST', body: { text: 'Ship it' } },
  ]);
  assert(notices.includes('Reply delivered.'));

  // A non-pending item hides Retry: the follow-up form is the right tool there.
  centers.items[0].status = 'answered';
  centers.filter = 'all';
  renderInbox();
  nodes.length = 0;
  visit(inboxList);
  const staleErrBox = nodes.find(n => n.className === 'center-delivery-error');
  assert(staleErrBox, 'Delivery error box still rendered');
  assert(
    !staleErrBox.children.some(c => c.tag === 'button' && c.textContent === 'Retry'),
    'Retry hidden on non-pending item'
  );
})().catch(err => { console.error(err); process.exit(1); });
'''
    subprocess.run(['node', '-e', script], check=True)



def test_inbox_reply_form_forces_only_followups_and_guards_enter():
    source = (Path(__file__).parents[1] / 'src/herdr_master/cockpit/static/app.js').read_text()
    helpers = source[
        source.index('const inboxReplyTimeoutMs'):source.index('const MACHINE_GET_PATHS')
    ]
    form_src = source[
        source.index('function buildInboxReplyForm('):
        source.index('// Construct Markdown with DOM nodes only')
    ]
    script = r'''
const assert = require('assert');
class Node {
  constructor(tag, value='') {
    this.tag = tag;
    this.value = value;
    this.textContent = value;
    this.className = '';
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.disabled = false;
  }
  append(...nodes) { this.children.push(...nodes); }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(type, fn) { this.listeners[type] = fn; }
  requestSubmit() { return this.onsubmit({ preventDefault() {} }); }
}
const document = { createElement: tag => new Node(tag) };
const text = (tag, content, cls='') => new Node(tag, content);
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;
const apiTimeoutMs = 30000;
const notices = [];
const notice = msg => notices.push(msg);
const apiCalls = [];
let api = async (url, method, body, opts) => {
  apiCalls.push({ url, method, body, opts });
  return { delivered: true };
};
const refreshCalls = [];
const refreshInbox = async () => { refreshCalls.push(1); };
const action = fn => async event => {
  try { await fn(event); } catch (error) { notice(error.message); }
};
''' + helpers + form_src + r'''
(async () => {
  const item = { id: 'drop:q1', title: 'Deploy?' };

  // Normal reply on a pending item: unforced, 80s timeout.
  const replyForm = buildInboxReplyForm(item);
  const [replyInput, replySend] = replyForm.children;
  replyInput.value = '  Ship it  ';
  await replyForm.requestSubmit();
  assert.deepStrictEqual(apiCalls, [{
    url: '/api/inbox/drop%3Aq1/reply',
    method: 'POST',
    body: { text: 'Ship it' },
    opts: { timeoutMs: 80000 },
  }]);
  assert.equal(replySend.disabled, false, 'Send re-enabled after success');
  assert.equal(replyInput.value, '', 'Input cleared after success');
  assert(notices.includes('Reply delivered.'), 'success notice');

  // Follow-up on an answered item: explicitly opts in to force.
  const followUpForm = buildInboxReplyForm(item, { followUp: true });
  const [followUpInput] = followUpForm.children;
  followUpInput.value = 'Also bump the changelog';
  await followUpForm.requestSubmit();
  assert.deepStrictEqual(apiCalls[1], {
    url: '/api/inbox/drop%3Aq1/reply',
    method: 'POST',
    body: { text: 'Also bump the changelog', force: true },
    opts: { timeoutMs: 80000 },
  });
  assert(notices.includes('Follow-up reply delivered.'), 'follow-up success notice');

  // Enter key guards: repeated keydown and disabled Send must not submit.
  const form = buildInboxReplyForm(item);
  const [input, send] = form.children;
  input.value = 'again';
  const before = apiCalls.length;
  input.listeners.keydown({ key: 'Enter', repeat: true, preventDefault() {} });
  assert.equal(apiCalls.length, before, 'e.repeat must not submit');
  send.disabled = true;
  input.listeners.keydown({ key: 'Enter', repeat: false, preventDefault() {} });
  assert.equal(apiCalls.length, before, 'disabled Send must not submit');
  send.disabled = false;
  let submitted = 0;
  form.requestSubmit = () => { submitted += 1; };
  input.listeners.keydown({ key: 'Enter', repeat: false, preventDefault() {} });
  assert.equal(submitted, 1, 'plain Enter submits');

  // Skipped (item no longer pending): text is preserved and the notice is truthful.
  api = async () => ({
    delivered: false, delivery: { sent: false, skipped: true, reason: 'not_pending' },
  });
  const skippedForm = buildInboxReplyForm(item);
  skippedForm.children[0].value = 'keep me';
  const refreshesBeforeSkip = refreshCalls.length;
  await skippedForm.requestSubmit();
  assert.equal(skippedForm.children[0].value, 'keep me', 'Skipped reply keeps textarea text');
  assert.equal(skippedForm.children[1].disabled, false, 'Send re-enabled after skip');
  // Skip path must not call refreshInbox: renderInbox would rebuild the list and drop the text.
  assert.equal(refreshCalls.length, refreshesBeforeSkip, 'skip path must not refresh the list');
  assert(
    notices.at(-1) ===
      'Item already answered - reply not delivered. Use Send follow-up to force delivery.',
    'truthful skip notice'
  );
  assert(!notices.includes('Reply recorded, but not delivered to the source session.'));

  // Send is re-enabled even when the POST fails.
  const failing = buildInboxReplyForm(item);
  api = async () => { throw new Error('boom'); };
  failing.children[0].value = 'x';
  await failing.requestSubmit();
  assert.equal(failing.children[1].disabled, false, 'Send re-enabled after error');
  assert(notices.includes('boom'), 'error surfaced via notice');
})().catch(err => { console.error(err); process.exit(1); });
'''
    subprocess.run(['node', '-e', script], check=True)


def test_inbox_choice_button_skip_keeps_card_and_skips_refresh():
    """A choice whose item was answered elsewhere must not rebuild the list.

    refreshInbox -> renderInbox does list.replaceChildren(); calling it on the
    skip path would discard the stale card (and any typed reply) before the
    user reads the truthful notice. The periodic poll refreshes the list.
    """
    source = (Path(__file__).parents[1] / 'src/herdr_master/cockpit/static/app.js').read_text()
    start = source.index('function buildInboxReplyForm(')
    end = source.index("$('#inbox-filters').onclick=")
    snippet = source[start:end]
    # Real button factory so the choice handler goes through the same action() wrapper.
    buttons = source[
        source.index('function centerButton('):source.index('function confirmDeletion(')
    ]
    helpers = source[
        source.index('const inboxReplyTimeoutMs'):source.index('const MACHINE_GET_PATHS')
    ]
    script = r'''
const assert = require('assert');
class Node {
  constructor(tag, value='') {
    this.tag = tag;
    this.value = value;
    this.textContent = value;
    this.className = '';
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.disabled = false;
    this.open = false;
    this.classList = { add() {} };
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.rebuilt = (this.rebuilt || 0) + 1; this.children = nodes; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(type, fn) { this.listeners[type] = fn; }
}
const inboxList = new Node('div');
const document = { createElement: tag => new Node(tag), createTextNode: v => new Node('text', v) };
const $ = sel => (sel === '#inbox-list' ? inboxList : new Node('div'));
const text = (tag, content, cls='') => {
  const n = new Node(tag, content);
  n.className = cls;
  return n;
};
const nice = v => String(v);
const pill = v => text('span', String(v), 'center-pill');
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;
const sourceName = () => 'drop';
const apiTimeoutMs = 30000;
const notices = [];
const notice = msg => notices.push(msg);
const refreshCalls = [];
const refreshInbox = async () => { refreshCalls.push(1); };
const inboxOpenState = new Map();
const openTerminal = () => {};
const centers = {
  filter: 'pending',
  items: [{
    id: 'drop:q1', kind: 'question', status: 'pending', title: 'Deploy?', body: 'Ready?',
    options: ['Yes', 'No'], source_terminal: 't78',
  }],
};
let api = async (url, method, body, opts) => ({
  delivered: false, delivery: { sent: false, skipped: true, reason: 'not_pending' },
});
const action = fn => async event => {
  try { await fn(event); } catch (error) { notice(error.message); }
};
''' + helpers + buttons + snippet + r'''
(async () => {
  renderInbox();
  const nodes = [];
  function visit(n) { nodes.push(n); (n.children || []).forEach(visit); }
  visit(inboxList);
  const choices = nodes.find(n => n.className.split(' ').includes('center-choices'));
  assert(choices, 'Expected choice buttons for a pending item with options');
  const yes = choices.children.find(c => c.textContent === 'Yes');
  assert(yes, 'Expected the "Yes" choice button');
  assert.equal(inboxList.rebuilt, 1, 'Initial render rebuilt the list exactly once');

  await yes.onclick();
  assert(refreshCalls.length === 0, 'Skip path must not call refreshInbox (it rebuilds the list)');
  assert.equal(inboxList.rebuilt, 1, 'List not rebuilt on skip; stale card stays attached');
  assert.equal(inboxList.children.length, 1, 'Original card still the only child');
  assert.equal(yes.disabled, false, 'Choice button re-enabled after skip');
  assert(
    notices.at(-1) ===
      'Item already answered - reply not delivered. Use Send follow-up to force delivery.',
    'truthful skip notice'
  );
  assert(!notices.includes('Reply delivered.'), 'No false success notice');

  // Control: a real delivery still refreshes the list.
  api = async () => ({ delivered: true });
  await yes.onclick();
  assert.equal(refreshCalls.length, 1, 'Delivered reply refreshes the list');
})().catch(err => { console.error(err); process.exit(1); });
'''
    subprocess.run(['node', '-e', script], check=True)


def test_plan_detail_shows_populated_metadata_and_hides_missing_fields():
    source = (Path(__file__).parents[1] / 'src/herdr_master/cockpit/static/app.js').read_text()
    helpers = source[source.index('const viewNames='):source.index('function countBadge(')]
    md_fn = source[source.index('function renderCenterMarkdown('):source.index('function renderInbox()')]
    plan_fn = source[source.index('function appendPlanMetaChips('):source.index("$('#plans-filters').onclick=")]
    script = r'''
const assert = require('assert');
class Node {
  constructor(tag, value='') {
    this.tag = tag;
    this.value = value;
    this.textContent = value;
    this.className = '';
    this.id = '';
    this.children = [];
    this.attrs = {};
    this.classList = { add: c => { this.className = `${this.className} ${c}`.trim(); } };
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener() {}
  focus() {}
}
const planList = new Node('div');
const planDetail = new Node('div');
const document = {
  createElement: tag => new Node(tag),
  createTextNode: value => new Node('#text', value),
};
const $ = sel => (sel === '#plans-list' ? planList : sel === '#plan-detail' ? planDetail : new Node('div'));
const text = (tag, content, cls='') => {
  const n = new Node(tag, content);
  n.className = cls;
  return n;
};
const tr = (key, fallback) => fallback ?? key;
const trStatus = (raw, fallback) => fallback ?? raw;
const pill = v => text('span', v, 'center-pill');
const centerButton = (label, handler, cls='') => { const b = text('button', label, cls); b.onclick = handler; return b; };
const sessionButton = () => text('button', 'Open Session');
const action = fn => fn;
const confirmDeletion = async () => true;
const api = async () => ({});
const path = t => `/api/terminals/${t}`;
const notice = () => {};
const refreshPlans = async () => {};
const centers = { plans: [], planFilter: 'all', selected: 'drop:1', detail: null, view: 'plan' };
''' + helpers + md_fn + plan_fn + r'''
function collect(root) {
  const out = [];
  (function visit(n) { out.push(n); (n.children || []).forEach(visit); })(root);
  return out;
}
function textOf(node) {
  return (node.children && node.children.length)
    ? node.children.map(textOf).join('')
    : String(node.textContent || node.value || '');
}

// 1. Plan with missing optional fields: no empty chips, only Plan tab, raw stem suppressed.
centers.detail = {
  id: 'drop:1',
  title: 'Minimal Plan',
  status: 'pending',
  source_role: 'aihead',
  source_name: '1798713526097-e65291c3',
  source_terminal: null,
  persona: null,
  harness: null,
  model: null,
  effort: null,
  views: {
    plan: { content: '# Hello' },
    summary: { content: '' },
    spec: { content: '' },
    prompt: { content: '' },
  },
  artifacts: [],
};
renderPlanDetail();
let nodes = collect(planDetail);
assert.equal(nodes.filter(n => n.className.includes('meta-chip')).length, 0, 'No empty metadata chips');
assert.equal(nodes.filter(n => n.attrs.role === 'tab').length, 1, 'Only populated Plan tab shown');
const sourceNode = nodes.find(n => n.className === 'center-source');
assert.equal(sourceNode.textContent, 'AiHead', 'Raw drop stem suppressed from sourceName');

// 2. Plan with populated metadata + prompt view: chips & tabs rendered.
centers.detail = {
  id: 'drop:2',
  title: 'Rich Plan',
  status: 'pending',
  source_role: 'aihead',
  source_name: 'Lead',
  source_terminal: 't2r3',
  persona: 'human-architect',
  harness: 'agy',
  model: 'gemini-3-pro',
  effort: 'high',
  created_ms: 1798713526097,
  views: {
    plan: { content: '# Plan' },
    summary: { content: '' },
    spec: { content: '' },
    prompt: { content: 'Original user prompt' },
  },
  artifacts: [],
};
renderPlanDetail();
nodes = collect(planDetail);
const chipTexts = nodes.filter(n => n.className.includes('meta-chip')).map(textOf);
assert(chipTexts.some(t => t.includes('t2r3')), 'Terminal chip shown');
assert(chipTexts.some(t => t.includes('human-architect')), 'Persona chip shown');
assert(chipTexts.some(t => t.includes('agy')), 'Harness chip shown');
assert(chipTexts.some(t => t.includes('gemini-3-pro · high')), 'Model + effort chip shown');
const tabIds = nodes.filter(n => n.attrs.role === 'tab').map(n => n.id);
assert.deepStrictEqual(tabIds, ['plan-tab-plan', 'plan-tab-prompt'], 'Only populated tabs shown');
'''
    subprocess.run(['node', '-e', script], check=True)
