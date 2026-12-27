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
''' + snippet + r'''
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
})().catch(err => { console.error(err); process.exit(1); });
'''
    subprocess.run(['node', '-e', script], check=True)

