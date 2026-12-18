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
const root=renderCenterMarkdown('# Heading\n\n<script>alert(1)</script> **bold** *em* `code`\n\n- one\n- two\n\n1. first\n\n```js\n<img onerror=alert(1)>\n```\n\n[good](https://example.com) [bad](javascript:alert)');
const nodes=[];function visit(n) { nodes.push(n); n.children.forEach(visit); } visit(root);
const assert=require('assert');
for(const tag of ['h1','strong','em','code','pre','ul','ol','li','a']) assert(nodes.some(n=>n.tag===tag), tag);
assert(!nodes.some(n=>['script','img'].includes(n.tag)));
assert(nodes.some(n=>n.value.includes('<script>')));
assert(nodes.some(n=>n.value.includes('javascript:')));
const link=nodes.find(n=>n.tag==='a');assert.equal(link.rel,'noopener noreferrer');assert.equal(link.href,'https://example.com/');
'''
    subprocess.run(['node', '-e', script], check=True)
