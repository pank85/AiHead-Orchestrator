import shutil
import subprocess
from pathlib import Path

import pytest


def test_terminal_copy_on_select_and_clipboard_fallbacks():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit terminal JavaScript")

    terminal_js = (
        Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static/terminal.js"
    )
    terminal_uri = terminal_js.as_uri()

    script = f"""
import assert from 'node:assert/strict';
import {{ pathToFileURL }} from 'node:url';

function makeEventTarget() {{
  const listeners = new Map();
  return {{
    listeners,
    addEventListener(type, fn) {{
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    }},
    removeEventListener(type, fn) {{
      listeners.get(type)?.delete(fn);
    }},
    dispatch(type, event = {{}}) {{
      for (const fn of [...(listeners.get(type) || [])]) fn(event);
    }},
  }};
}}

function makeElement(tagName) {{
  const target = makeEventTarget();
  const attrs = new Map();
  const children = [];
  const el = {{
    tagName: tagName.toUpperCase(),
    className: '',
    textContent: '',
    value: '',
    style: {{}},
    children,
    parentNode: null,
    isConnected: false,
    clientWidth: 800,
    clientHeight: 600,
    classList: {{
      add() {{}},
      remove() {{}},
    }},
    addEventListener: target.addEventListener,
    removeEventListener: target.removeEventListener,
    dispatch: target.dispatch,
    listeners: target.listeners,
    setAttribute(name, value) {{ attrs.set(name, String(value)); }},
    getAttribute(name) {{ return attrs.get(name) ?? null; }},
    append(...nodes) {{
      for (const node of nodes) {{
        node.parentNode = el;
        node.isConnected = el.isConnected || el === document.body;
        children.push(node);
      }}
    }},
    remove() {{
      if (!el.parentNode) return;
      const idx = el.parentNode.children.indexOf(el);
      if (idx >= 0) el.parentNode.children.splice(idx, 1);
      el.parentNode = null;
      el.isConnected = false;
    }},
    contains() {{ return false; }},
    focus(opts) {{
      focusCalls.push({{ el, opts }});
      document.activeElement = el;
    }},
    select() {{ el.selected = true; }},
    setSelectionRange(start, end) {{ el.selectionRange = [start, end]; }},
  }};
  return el;
}}

let focusCalls = [];
const previousFocus = makeElement('div');
previousFocus.id = 'xterm-helper';
const bodyEl = makeElement('body');
bodyEl.isConnected = true;

const savedRange = {{
  id: 'range-1',
  cloneRange() {{ return {{ id: 'range-1-clone' }}; }},
}};
let activeRanges = [savedRange];
const domSelection = {{
  get rangeCount() {{ return activeRanges.length; }},
  getRangeAt(i) {{ return activeRanges[i]; }},
  removeAllRanges() {{ activeRanges = []; }},
  addRange(r) {{ activeRanges.push(r); }},
}};

let execCommandResult = true;
const execCommandCalls = [];

const document = {{
  body: bodyEl,
  activeElement: previousFocus,
  fonts: {{ ready: Promise.resolve() }},
  createElement: makeElement,
  execCommand(cmd) {{
    execCommandCalls.push({{
      cmd,
      activeTag: document.activeElement?.tagName,
      activeParent: document.activeElement?.parentNode,
      activeValue: document.activeElement?.value,
      bodyChildren: [...bodyEl.children],
    }});
    return execCommandResult;
  }},
}};

const windowTarget = makeEventTarget();
const windowObj = {{
  ...windowTarget,
  getSelection() {{ return domSelection; }},
  Terminal: class {{
    constructor() {{
      this.cols = 80;
      this.rows = 24;
      this.options = {{}};
      this._selection = '';
      this._disposed = false;
      this._selectionDisposed = false;
      this._selectionListeners = new Set();
      this._dataListeners = new Set();
      this._keyHandler = null;
      this.written = [];
      this.pasted = [];
      this.focused = 0;
      this.clearSelectionCalls = 0;
    }}
    loadAddon() {{}}
    open() {{}}
    onData(fn) {{
      this._dataListeners.add(fn);
      return {{ dispose: () => this._dataListeners.delete(fn) }};
    }}
    onSelectionChange(fn) {{
      this._selectionListeners.add(fn);
      return {{
        dispose: () => {{
          this._selectionDisposed = true;
          this._selectionListeners.delete(fn);
        }},
      }};
    }}
    attachCustomKeyEventHandler(fn) {{ this._keyHandler = fn; }}
    hasSelection() {{ return this._selection.length > 0; }}
    getSelection() {{ return this._selection; }}
    clearSelection() {{
      this.clearSelectionCalls += 1;
      this._selection = '';
      this._emitSelectionChange();
    }}
    reset() {{
      this._selection = '';
      this._emitSelectionChange();
    }}
    write(data, cb) {{ this.written.push(data); if (typeof cb === 'function') cb(); }}
    paste(text) {{ this.pasted.push(text); }}
    focus() {{ this.focused += 1; }}
    dispose() {{ this._disposed = true; }}
    _setSelection(text) {{
      this._selection = text;
      this._emitSelectionChange();
    }}
    _emitSelectionChange() {{
      for (const fn of [...this._selectionListeners]) fn();
    }}
  }},
  FitAddon: {{
    FitAddon: class {{
      fit() {{}}
    }},
  }},
}};

class FakeWebSocket {{
  static OPEN = 1;
  constructor(url) {{
    this.url = url;
    this.readyState = FakeWebSocket.OPEN;
    this.sent = [];
  }}
  send(payload) {{ this.sent.push(payload); }}
  close() {{ this.readyState = 3; }}
}}

let clipboardWrites = [];
let clipboardImpl = {{
  writeText: async text => {{ clipboardWrites.push(text); }},
  readText: async () => 'pasted-from-clipboard',
}};
const navigatorObj = {{
  get clipboard() {{ return clipboardImpl; }},
}};

globalThis.window = windowObj;
globalThis.document = document;
Object.defineProperty(globalThis, 'navigator', {{ value: navigatorObj, configurable: true }});
globalThis.location = {{ protocol: 'http:', host: '127.0.0.1:8765' }};
globalThis.WebSocket = FakeWebSocket;
globalThis.ResizeObserver = class {{
  observe() {{}}
  disconnect() {{}}
}};
globalThis.requestAnimationFrame = () => 1;

const {{ TerminalPane }} = await import(pathToFileURL({terminal_js.as_posix()!r}).href);
assert.ok({terminal_uri!r});

const container = makeElement('div');
container.isConnected = true;
const pane = new TerminalPane(container, 'sess:1.0');
pane.mountAndConnect();

// 1. Immediate non-drag selection (e.g. double/triple-click or keyboard) copies via Clipboard API
// without clearing xterm selection or sending PTY data.
pane.term._setSelection('hello world');
await Promise.resolve();
assert.deepEqual(clipboardWrites, ['hello world']);
assert.equal(pane.term.getSelection(), 'hello world');
assert.equal(pane.term.clearSelectionCalls, 0);
assert.equal(pane.socket.sent.filter(s => s.includes('"input"')).length, 0);

// 2. Drag deferral: onSelectionChange during mousedown/pointerdown -> mouseup/pointerup
// does NOT spam clipboard or execCommand mid-drag, and copies once on mouseup/pointerup.
clipboardWrites = [];
pane.screen.dispatch('pointerdown', {{ button: 0 }});
pane.screen.dispatch('mousedown', {{ button: 0 }});
pane.term._setSelection('h');
pane.term._setSelection('he');
pane.term._setSelection('hello drag');
await Promise.resolve();
assert.deepEqual(clipboardWrites, []);
assert.equal(execCommandCalls.length, 0);
windowObj.dispatch('pointerup', {{ button: 0 }});
windowObj.dispatch('mouseup', {{ button: 0 }});
await Promise.resolve();
assert.deepEqual(clipboardWrites, ['hello drag']);

// 2b. Drag ending with empty selection does not copy.
clipboardWrites = [];
pane.screen.dispatch('mousedown', {{ button: 0 }});
pane.term._setSelection('temp');
pane.term._setSelection('');
windowObj.dispatch('mouseup', {{ button: 0 }});
await Promise.resolve();
assert.deepEqual(clipboardWrites, []);

// 2c. Right-click (button: 2) does not enter drag-deferral mode.
pane.screen.dispatch('mousedown', {{ button: 2 }});
pane.term._setSelection('right-click-after');
await Promise.resolve();
assert.deepEqual(clipboardWrites, ['right-click-after']);

// 3. Fallback when navigator.clipboard is undefined (non-HTTPS HTTP origin):
// runs execCommand('copy') synchronously, appends/removes offscreen textarea on document.body,
// and restores activeElement and DOM selection.
clipboardImpl = undefined;
execCommandCalls.length = 0;
focusCalls = [];
document.activeElement = previousFocus;
activeRanges = [savedRange];
pane.term._setSelection('http origin text');
assert.equal(execCommandCalls.length, 1);
assert.equal(execCommandCalls[0].cmd, 'copy');
assert.equal(execCommandCalls[0].activeTag, 'TEXTAREA');
assert.equal(execCommandCalls[0].activeParent, bodyEl);
assert.equal(execCommandCalls[0].activeValue, 'http origin text');
assert.equal(bodyEl.children.length, 0);
assert.equal(pane.screen.children.some(c => c.tagName === 'TEXTAREA'), false);
assert.equal(pane.host.children.some(c => c.tagName === 'TEXTAREA'), false);
assert.equal(document.activeElement, previousFocus);
assert.deepEqual(focusCalls.at(-1), {{ el: previousFocus, opts: {{ preventScroll: true }} }});
assert.deepEqual(activeRanges, [{{ id: 'range-1-clone' }}]);

// 4. Fallback when navigator.clipboard.writeText rejects.
execCommandCalls.length = 0;
clipboardImpl = {{
  writeText: async () => {{ throw new Error('NotAllowedError'); }},
  readText: async () => 'pasted',
}};
pane.term._setSelection('rejected clipboard');
await new Promise(resolve => setTimeout(resolve, 0));
assert.equal(execCommandCalls.length, 1);
assert.equal(execCommandCalls[0].activeValue, 'rejected clipboard');

// 5. Empty selection, clearSelection(), and term.reset() / pane.replace() do not copy.
execCommandCalls.length = 0;
clipboardWrites = [];
clipboardImpl = {{
  writeText: async text => {{ clipboardWrites.push(text); }},
  readText: async () => 'pasted',
}};
pane.term._setSelection('');
pane.term.clearSelection();
pane.replace('line 1\\nline 2');
await Promise.resolve();
assert.deepEqual(clipboardWrites, []);
assert.equal(execCommandCalls.length, 0);

// 6. When both writeText and execCommand fail, onSelectionChange stays silent (no error notice),
// whereas Ctrl+Shift+C shows a notice on total failure.
execCommandResult = false;
clipboardImpl = {{
  writeText: async () => {{ throw new Error('Blocked'); }},
  readText: async () => 'pasted-v',
}};
pane.term._setSelection('silent failure');
await new Promise(resolve => setTimeout(resolve, 0));
assert.equal(pane.status, undefined);

const notices = [];
const origNotice = pane.notice.bind(pane);
pane.notice = msg => {{ notices.push(msg); origNotice(msg); }};
const ctrlShiftCEvent = {{
  type: 'keydown',
  key: 'C',
  ctrlKey: true,
  shiftKey: true,
  altKey: false,
  metaKey: false,
  preventDefaultCalled: false,
  preventDefault() {{ this.preventDefaultCalled = true; }},
}};
assert.equal(pane.term._keyHandler(ctrlShiftCEvent), false);
assert.equal(ctrlShiftCEvent.preventDefaultCalled, true);
await new Promise(resolve => setTimeout(resolve, 0));
assert.equal(notices.length, 1);
assert.match(notices[0], /Copy failed: Blocked/);

// 7. Ctrl+Shift+C succeeds via execCommand fallback when Clipboard API is unavailable.
execCommandResult = true;
execCommandCalls.length = 0;
clipboardImpl = undefined;
assert.equal(pane.term._keyHandler(ctrlShiftCEvent), false);
assert.equal(execCommandCalls.length, 1);
assert.equal(execCommandCalls[0].activeValue, 'silent failure');

// 8. Ctrl+C, Ctrl+V, Meta+V, and Ctrl+Shift+V preserve existing behavior.
assert.equal(
  pane.term._keyHandler({{ type: 'keydown', key: 'c', ctrlKey: true, shiftKey: false }}),
  true,
);
assert.equal(
  pane.term._keyHandler({{
    type: 'keydown', key: 'v', ctrlKey: true, shiftKey: false, altKey: false,
  }}),
  false,
);
assert.equal(
  pane.term._keyHandler({{
    type: 'keydown', key: 'v', metaKey: true, shiftKey: false, altKey: false,
  }}),
  false,
);
clipboardImpl = {{
  writeText: async () => {{}},
  readText: async () => 'pasted-v',
}};
const ctrlShiftVEvent = {{
  type: 'keydown',
  key: 'V',
  ctrlKey: true,
  shiftKey: true,
  preventDefault() {{}},
}};
assert.equal(pane.term._keyHandler(ctrlShiftVEvent), false);
await new Promise(resolve => setTimeout(resolve, 0));
assert.deepEqual(pane.term.pasted, ['pasted-v']);

// 10. Range copy never focuses a hidden textarea. execCommand runs against the previous focus.
document.createRange = () => ({{ selectNodeContents() {{}} }});
execCommandCalls.length = 0;
focusCalls = [];
clipboardImpl = undefined;
execCommandResult = true;
document.activeElement = previousFocus;
pane.term._setSelection('range copy');
assert.equal(execCommandCalls.length, 1);
assert.equal(execCommandCalls[0].activeTag, 'DIV');
assert.notEqual(execCommandCalls[0].activeValue, 'range copy');
assert.equal(document.activeElement, previousFocus);
assert.equal(focusCalls.some(call => call.el.tagName === 'TEXTAREA'), false);
delete document.createRange;

// 11. Textarea fallback restores the xterm helper explicitly after the temporary focus.
const helper = makeElement('textarea');
helper.className = 'xterm-helper-textarea';
pane.term.textarea = helper;
pane.term.focused = 0;
execCommandCalls.length = 0;
focusCalls = [];
document.activeElement = helper;
pane.term._setSelection('restore helper');
assert.equal(execCommandCalls.length, 1);
assert.equal(execCommandCalls[0].activeTag, 'TEXTAREA');
assert.equal(execCommandCalls[0].activeValue, 'restore helper');
assert.equal(document.activeElement, helper);
assert.ok(pane.term.focused >= 1);
assert.equal(bodyEl.children.length, 0);

// 12. PTY writes suppress selection-copy until term.write's callback, then copy works again.
clipboardWrites = [];
clipboardImpl = {{
  writeText: async text => {{ clipboardWrites.push(text); }},
  readText: async () => 'pasted',
}};
const origWrite = (data, cb) => {{ pane.term.written.push(data); if (typeof cb === 'function') cb(); }};
pane.term.write = (data, cb) => {{
  origWrite(data);
  pane.term._setSelection('during-pty');
  if (typeof cb === 'function') cb();
}};
pane.socket.onmessage({{ data: JSON.stringify({{ type: 'output', data: btoa('hi') }}) }});
await Promise.resolve();
assert.deepEqual(clipboardWrites, []);
pane.term.write = origWrite;
pane.term._setSelection('after pty');
await Promise.resolve();
assert.deepEqual(clipboardWrites, ['after pty']);

// 13. A deferred write callback must release the guard without a timeout.
// xterm WriteBuffer.write queues _innerWrite and only then invokes the callback.
clipboardWrites = [];
let deferredWrite = null;
pane.term.write = (data, cb) => {{
  origWrite(data);
  deferredWrite = cb;
}};
const pendingTimers = [];
const origSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...args) => {{
  if (ms >= 1000) {{
    pendingTimers.push({{fn, ms}});
    return 0;
  }}
  return origSetTimeout(fn, ms, ...args);
}};
try {{
  pane.writePty('chunk');
  assert.equal(typeof deferredWrite, 'function');
  pane.term._setSelection('stale-before-callback');
  await Promise.resolve();
  assert.deepEqual(clipboardWrites, [], 'selection-copy must stay suppressed until the write callback');
  deferredWrite();
  assert.equal(pendingTimers.length, 0, 'must not arm a timeout to release the copy guard');
  pane.term._setSelection('fresh-after-callback');
  await Promise.resolve();
  assert.deepEqual(clipboardWrites, ['fresh-after-callback']);
}} finally {{
  globalThis.setTimeout = origSetTimeout;
  pane.term.write = origWrite;
}}

// 14. replace() and a queued write share one refcount. reset()'s synchronous
// selection-change must not copy, and replace must not drop a guard that the
// still-queued write needs.
clipboardWrites = [];
const queued = [];
pane.term.write = (data, cb) => {{
  origWrite(data);
  queued.push(cb);
}};
const beforeReplace = pane.outputGuard || 0;
pane.writePty('still-queued');
pane.replace('line a\\nline b');
assert.equal(queued.length, 2);
assert.ok((pane.outputGuard || 0) > beforeReplace);
pane.term._setSelection('stale-during-replace');
await Promise.resolve();
assert.deepEqual(clipboardWrites, []);
queued[1]();
assert.ok(pane.suppressSelectionCopy, 'replace callback must not clear a guard a queued write still holds');
assert.ok((pane.outputGuard || 0) > 0);
pane.term._setSelection('still-stale');
await Promise.resolve();
assert.deepEqual(clipboardWrites, []);
queued[0]();
assert.equal(pane.outputGuard || 0, 0);
assert.equal(pane.suppressSelectionCopy, false);
pane.term._setSelection('after both callbacks');
await Promise.resolve();
assert.deepEqual(clipboardWrites, ['after both callbacks']);
pane.term.write = origWrite;

// 9. destroy() disposes selection listener, removes DOM listeners, and ignores later selections.
clipboardWrites = [];
pane.destroy();
assert.equal(pane.term._selectionDisposed, true);
assert.equal(pane.screen.listeners.get('pointerdown')?.size ?? 0, 0);
assert.equal(pane.screen.listeners.get('mousedown')?.size ?? 0, 0);
assert.equal(windowObj.listeners.get('pointerup')?.size ?? 0, 0);
assert.equal(windowObj.listeners.get('mouseup')?.size ?? 0, 0);
assert.equal(windowObj.listeners.get('pointercancel')?.size ?? 0, 0);
assert.equal(windowObj.listeners.get('blur')?.size ?? 0, 0);
pane.term._setSelection('after destroy');
pane.handleSelectionChange();
await Promise.resolve();
assert.deepEqual(clipboardWrites, []);
"""

    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
