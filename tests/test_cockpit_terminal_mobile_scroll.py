import shutil
import subprocess
from pathlib import Path

import pytest


def test_terminal_mobile_touch_scroll_and_scrollable_state():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the Cockpit terminal JavaScript")

    terminal_js = (
        Path(__file__).resolve().parents[1]
        / "src/herdr_master/cockpit/static/terminal.js"
    )

    script = f"""
import assert from 'node:assert/strict';
import {{ pathToFileURL }} from 'node:url';

function makeEventTarget() {{
  const listeners = new Map();
  return {{
    listeners,
    addEventListener(type, fn, opts) {{
      if (!listeners.has(type)) listeners.set(type, new Map());
      listeners.get(type).set(fn, opts);
    }},
    removeEventListener(type, fn) {{
      listeners.get(type)?.delete(fn);
    }},
    dispatch(type, event = {{}}) {{
      for (const fn of [...(listeners.get(type)?.keys() || [])]) fn(event);
    }},
  }};
}}

function makeElement(tagName, {{ className = '', clientWidth = 360, clientHeight = 600 }} = {{}}) {{
  const target = makeEventTarget();
  const attrs = new Map();
  const children = [];
  const el = {{
    tagName: tagName.toUpperCase(),
    className,
    style: {{}},
    children,
    parentNode: null,
    isConnected: false,
    clientWidth,
    clientHeight,
    classList: {{ add() {{}}, remove() {{}} }},
    addEventListener: target.addEventListener,
    removeEventListener: target.removeEventListener,
    dispatch: target.dispatch,
    listeners: target.listeners,
    setAttribute(name, value) {{ attrs.set(name, String(value)); }},
    getAttribute(name) {{ return attrs.get(name) ?? null; }},
    append(...nodes) {{
      for (const node of nodes) {{
        node.parentNode = el;
        node.isConnected = el.isConnected;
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
    closest(selector) {{
      const cls = selector.startsWith('.') ? selector.slice(1) : selector;
      let cur = el;
      while (cur) {{
        if ((cur.className || '').split(/\\s+/).includes(cls)) return cur;
        cur = cur.parentNode;
      }}
      return null;
    }},
    querySelector(selector) {{
      const cls = selector.startsWith('.') ? selector.slice(1) : selector;
      for (const child of children) {{
        if ((child.className || '').split(/\\s+/).includes(cls)) return child;
        const found = child.querySelector?.(selector);
        if (found) return found;
      }}
      return null;
    }},
    contains() {{ return false; }},
  }};
  return el;
}}

const bodyEl = makeElement('body');
bodyEl.isConnected = true;

const document = {{
  body: bodyEl,
  activeElement: null,
  fonts: {{ ready: Promise.resolve() }},
  createElement: tag => makeElement(tag),
}};

const windowTarget = makeEventTarget();
let constructedOptions = null;

class FakeTerminal {{
  constructor(opts) {{
    constructedOptions = opts;
    this.options = {{ ...opts }};
    this.cols = 45;
    this.rows = 30;
    this.focused = 0;
    this.scrollCalls = [];
    this._selection = '';
    this._listeners = {{
      data: new Set(),
      selection: new Set(),
      scroll: new Set(),
      writeParsed: new Set(),
      resize: new Set(),
      bufferChange: new Set(),
    }};
    this._disposedCounts = {{ scroll: 0, writeParsed: 0, resize: 0, bufferChange: 0 }};
    this._normalBuf = {{ type: 'normal', baseY: 0, viewportY: 0 }};
    this._altBuf = {{ type: 'alternate', baseY: 0, viewportY: 0 }};
    this._activeBuf = this._normalBuf;
    this.buffer = {{
      get active() {{ return self._activeBuf; }},
      onBufferChange: fn => {{
        this._listeners.bufferChange.add(fn);
        return {{
          dispose: () => {{
            this._disposedCounts.bufferChange += 1;
            this._listeners.bufferChange.delete(fn);
          }},
        }};
      }},
    }};
    const self = this;
    this.element = makeElement('div', {{ className: 'xterm' }});
    this._xtermScreen = makeElement('div', {{
      className: 'xterm-screen',
      clientWidth: 346,
      clientHeight: 450,
    }});
    this._scrollbar = makeElement('div', {{ className: 'scrollbar vertical' }});
    this._slider = makeElement('div', {{ className: 'slider' }});
    this._scrollbar.append(this._slider);
    this.element.append(this._xtermScreen, this._scrollbar);
  }}
  loadAddon() {{}}
  open(host) {{ host.append(this.element); }}
  onData(fn) {{
    this._listeners.data.add(fn);
    return {{ dispose: () => this._listeners.data.delete(fn) }};
  }}
  onSelectionChange(fn) {{
    this._listeners.selection.add(fn);
    return {{ dispose: () => this._listeners.selection.delete(fn) }};
  }}
  onScroll(fn) {{
    this._listeners.scroll.add(fn);
    return {{
      dispose: () => {{
        this._disposedCounts.scroll += 1;
        this._listeners.scroll.delete(fn);
      }},
    }};
  }}
  onWriteParsed(fn) {{
    this._listeners.writeParsed.add(fn);
    return {{
      dispose: () => {{
        this._disposedCounts.writeParsed += 1;
        this._listeners.writeParsed.delete(fn);
      }},
    }};
  }}
  onResize(fn) {{
    this._listeners.resize.add(fn);
    return {{
      dispose: () => {{
        this._disposedCounts.resize += 1;
        this._listeners.resize.delete(fn);
      }},
    }};
  }}
  attachCustomKeyEventHandler() {{}}
  hasSelection() {{ return this._selection.length > 0; }}
  getSelection() {{ return this._selection; }}
  focus() {{ this.focused += 1; }}
  reset() {{ this._normalBuf.baseY = 0; this._normalBuf.viewportY = 0; }}
  write(_data, cb) {{ if (typeof cb === 'function') cb(); }}
  dispose() {{}}
  scrollLines(n) {{
    assert.equal(Number.isInteger(n), true, 'scrollLines must receive an integer');
    this.scrollCalls.push(n);
    const nextY = this._activeBuf.viewportY + n;
    this._activeBuf.viewportY = Math.max(0, Math.min(this._activeBuf.baseY, nextY));
    for (const fn of this._listeners.scroll) fn();
  }}
  _emit(name) {{ for (const fn of this._listeners[name]) fn(); }}
  _setSelection(text) {{ this._selection = text; this._emit('selection'); }}
}}

const windowObj = {{
  ...windowTarget,
  Terminal: FakeTerminal,
  FitAddon: {{ FitAddon: class {{ fit() {{}} }} }},
}};

class FakeWebSocket {{
  static OPEN = 1;
  constructor() {{ this.readyState = FakeWebSocket.OPEN; }}
  send() {{}}
  close() {{ this.readyState = 3; }}
}}

const clipboardWrites = [];
globalThis.window = windowObj;
globalThis.document = document;
Object.defineProperty(globalThis, 'navigator', {{
  value: {{ clipboard: {{ writeText: async t => {{ clipboardWrites.push(t); }} }} }},
  configurable: true,
}});
globalThis.location = {{ protocol: 'http:', host: '127.0.0.1:7420' }};
globalThis.WebSocket = FakeWebSocket;
globalThis.ResizeObserver = class {{ observe() {{}} disconnect() {{}} }};
globalThis.requestAnimationFrame = () => 1;

const {{ TerminalPane }} = await import(pathToFileURL({terminal_js.as_posix()!r}).href);
const container = makeElement('div');
container.isConnected = true;
const pane = new TerminalPane(container, 't-mobile');
pane.mountAndConnect();

// 1. Theme includes readable scrollbar slider tokens via public options API.
assert.ok(constructedOptions.theme.scrollbarSliderBackground);
assert.ok(constructedOptions.theme.scrollbarSliderHoverBackground);
assert.ok(constructedOptions.theme.scrollbarSliderActiveBackground);

// 2. touchmove listener is registered non-passive so preventDefault works when scrolling.
const moveOpts = pane.host.listeners.get('touchmove').get(pane.onTouchMove);
assert.deepEqual(moveOpts, {{ passive: false }});

// 3. data-scrollable tracks normal history vs empty vs alternate buffer.
assert.equal(pane.host.getAttribute('data-scrollable'), 'false');
pane.term._normalBuf.baseY = 120;
pane.term._normalBuf.viewportY = 120;
pane.term._emit('writeParsed');
assert.equal(pane.host.getAttribute('data-scrollable'), 'true');

// 4. Vertical touch swipe down scrolls up proportionally (450px / 30 rows = 15px/line),
// suppresses trailing synthetic click focus, and does not trigger copy-on-select.
const makeTouchEvent = (touches, target = pane.term._xtermScreen) => ({{
  touches,
  target,
  cancelable: true,
  defaultPrevented: false,
  preventDefault() {{ this.defaultPrevented = true; }},
}});

pane.term.focused = 0;
pane.screen.dispatch('pointerdown', {{
  button: 0,
  pointerType: 'touch',
  target: pane.term._xtermScreen,
}});
const startEv = makeTouchEvent([{{ identifier: 1, clientX: 180, clientY: 100 }}]);
pane.host.dispatch('touchstart', startEv);
// Sub-threshold jitter: must not preventDefault or scroll
const jitterEv = makeTouchEvent([{{ identifier: 1, clientX: 181, clientY: 106 }}]);
pane.host.dispatch('touchmove', jitterEv);
assert.equal(jitterEv.defaultPrevented, false);
assert.deepEqual(pane.term.scrollCalls, []);
// Cross threshold + accumulate sub-line steps (100 -> 145 = +45px => -3 lines)
const move1 = makeTouchEvent([{{ identifier: 1, clientX: 180, clientY: 122 }}]);
pane.host.dispatch('touchmove', move1);
assert.equal(move1.defaultPrevented, true);
assert.equal(pane.isSelecting, false, 'touch scroll must cancel selection-copy drag');
const move2 = makeTouchEvent([{{ identifier: 1, clientX: 180, clientY: 145 }}]);
pane.host.dispatch('touchmove', move2);
assert.equal(move2.defaultPrevented, true);
assert.deepEqual(pane.term.scrollCalls, [-1, -2]);
assert.equal(pane.term._normalBuf.viewportY, 117);
pane.host.dispatch('touchend', makeTouchEvent([]));
windowObj.dispatch('pointerup', {{ button: 0 }});
// Trailing synthetic click right after touch scroll must NOT focus terminal
pane.screen.dispatch('click', {{ target: pane.term._xtermScreen }});
assert.equal(pane.term.focused, 0);

// 5. Short tap right after touch scroll clears suppression on new touchstart and focuses terminal.
pane.host.dispatch('touchstart', makeTouchEvent([{{ identifier: 2, clientX: 180, clientY: 150 }}]));
const tinyMove = makeTouchEvent([{{ identifier: 2, clientX: 182, clientY: 154 }}]);
pane.host.dispatch('touchmove', tinyMove);
assert.equal(tinyMove.defaultPrevented, false);
pane.host.dispatch('touchend', makeTouchEvent([]));
pane.screen.dispatch('click', {{ target: pane.term._xtermScreen }});
assert.equal(pane.term.focused, 1);

// 6. Horizontal swipe is ignored and never prevented.
pane.term.scrollCalls.length = 0;
pane.host.dispatch('touchstart', makeTouchEvent([{{ identifier: 3, clientX: 100, clientY: 200 }}]));
const horizEv = makeTouchEvent([{{ identifier: 3, clientX: 140, clientY: 203 }}]);
pane.host.dispatch('touchmove', horizEv);
assert.equal(horizEv.defaultPrevented, false);
assert.deepEqual(pane.term.scrollCalls, []);
pane.host.dispatch('touchend', makeTouchEvent([]));

// 7. Multi-touch (pinch-zoom) is never prevented or scrolled (2-finger start or join).
pane.host.dispatch('touchstart', makeTouchEvent([
  {{ identifier: 4, clientX: 100, clientY: 200 }},
  {{ identifier: 5, clientX: 200, clientY: 300 }},
]));
const pinchMove = makeTouchEvent([
  {{ identifier: 4, clientX: 80, clientY: 160 }},
  {{ identifier: 5, clientX: 220, clientY: 340 }},
]);
pane.host.dispatch('touchmove', pinchMove);
assert.equal(pinchMove.defaultPrevented, false);
assert.deepEqual(pane.term.scrollCalls, []);
pane.host.dispatch('touchend', makeTouchEvent([]));

pane.host.dispatch('touchstart', makeTouchEvent([{{ identifier: 6, clientX: 150, clientY: 200 }}]));
const joinPinch = makeTouchEvent([
  {{ identifier: 6, clientX: 150, clientY: 230 }},
  {{ identifier: 7, clientX: 220, clientY: 260 }},
]);
pane.host.dispatch('touchmove', joinPinch);
assert.equal(joinPinch.defaultPrevented, false);
assert.deepEqual(pane.term.scrollCalls, []);
pane.host.dispatch('touchend', makeTouchEvent([]));

// 8. Scrollbar touches/pointers stay with xterm and suppress trailing click focus.
pane.term.focused = 0;
pane.screen.dispatch('pointerdown', {{
  button: 0,
  pointerType: 'touch',
  target: pane.term._slider,
}});
assert.equal(pane.isSelecting, false);
pane.host.dispatch(
  'touchstart',
  makeTouchEvent([{{ identifier: 8, clientX: 350, clientY: 200 }}], pane.term._slider),
);
const sbMove = makeTouchEvent([{{ identifier: 8, clientX: 350, clientY: 120 }}], pane.term._slider);
pane.host.dispatch('touchmove', sbMove);
assert.equal(sbMove.defaultPrevented, false);
assert.deepEqual(pane.term.scrollCalls, []);
pane.host.dispatch('touchend', makeTouchEvent([], pane.term._slider));
windowObj.dispatch('pointerup', {{ button: 0 }});
pane.screen.dispatch('click', {{ target: pane.term._xtermScreen }});
pane.screen.dispatch('click', {{ target: pane.term._scrollbar }});
assert.equal(pane.term.focused, 0);

// 9. Desktop mouse click focuses; desktop drag selection copies once on mouseup.
pane.screen.dispatch('pointerdown', {{
  button: 0,
  pointerType: 'mouse',
  target: pane.term._xtermScreen,
}});
pane.term._setSelection('desktop selected');
await Promise.resolve();
assert.deepEqual(clipboardWrites, []);
windowObj.dispatch('pointerup', {{ button: 0 }});
await Promise.resolve();
assert.deepEqual(clipboardWrites, ['desktop selected']);
pane.screen.dispatch('click', {{ target: pane.term._xtermScreen }});
assert.equal(pane.term.focused, 1);

// 10. Font size change updates dynamic cell height calculation (e.g. 420px / 20 rows = 21px/line).
pane.term.rows = 20;
pane.term._xtermScreen.clientHeight = 420;
pane.setFontSize(18);
assert.equal(pane.getTouchLineHeight(), 21);

// 11. Alternate screen sets data-scrollable="false" and does not intercept vertical touch swipes.
pane.term._activeBuf = pane.term._altBuf;
pane.term._emit('bufferChange');
assert.equal(pane.host.getAttribute('data-scrollable'), 'false');
pane.host.dispatch('touchstart', makeTouchEvent([{{ identifier: 9, clientX: 180, clientY: 100 }}]));
const altMove = makeTouchEvent([{{ identifier: 9, clientX: 180, clientY: 200 }}]);
pane.host.dispatch('touchmove', altMove);
assert.equal(altMove.defaultPrevented, false);
assert.deepEqual(pane.term.scrollCalls, []);
pane.host.dispatch('touchend', makeTouchEvent([]));

pane.term._activeBuf = pane.term._normalBuf;
pane.term._emit('bufferChange');
assert.equal(pane.host.getAttribute('data-scrollable'), 'true');

// 12. destroy() disposes scroll subscriptions and removes all touch/click listeners.
pane.destroy();
assert.equal(pane.term._disposedCounts.scroll, 1);
assert.equal(pane.term._disposedCounts.writeParsed, 1);
assert.equal(pane.term._disposedCounts.resize, 1);
assert.equal(pane.term._disposedCounts.bufferChange, 1);
assert.equal(pane.host.listeners.get('touchstart')?.size ?? 0, 0);
assert.equal(pane.host.listeners.get('touchmove')?.size ?? 0, 0);
assert.equal(pane.host.listeners.get('touchend')?.size ?? 0, 0);
assert.equal(pane.host.listeners.get('touchcancel')?.size ?? 0, 0);
assert.equal(pane.screen.listeners.get('click')?.size ?? 0, 0);
"""

    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_terminal_mobile_scrollbar_css_and_public_api_constraints():
    static_dir = Path(__file__).resolve().parents[1] / "src/herdr_master/cockpit/static"
    styles = (static_dir / "styles.css").read_text(encoding="utf-8")
    terminal_js = (static_dir / "terminal.js").read_text(encoding="utf-8")

    # Public xterm APIs only in terminal.js (no private _core access)
    assert "_core" not in terminal_js

    # Touch action preserves pinch-zoom and horizontal pan on screen, and pinch-zoom on scrollbar
    assert ".terminal-host .xterm-screen {" in styles
    assert "touch-action: pan-x pinch-zoom;" in styles
    assert "touch-action: pinch-zoom;" in styles
    assert "overscroll-behavior: contain;" in styles

    # Mobile scrollbar is only forced visible when scrollback history exists
    assert "@media (hover: none), (pointer: coarse)" in styles
    scrollbar_selector = (
        '.terminal-host[data-scrollable="true"] '
        ".xterm .xterm-scrollable-element > .scrollbar.vertical"
    )
    assert scrollbar_selector in styles
    assert "pointer-events: auto;" in styles
