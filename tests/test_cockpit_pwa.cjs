const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../src/herdr_master/cockpit/static/sw.js'), 'utf8');

test('worker caches only the generic offline page and bypasses sensitive traffic', async () => {
  const handlers = {};
  const stored = new Map();
  const deleted = [];
  let offline = false;
  const cache = {
    put: async (key, value) => stored.set(key, value),
    match: async (key) => stored.get(key),
  };
  const response = { ok: true, type: 'basic', headers: new Headers({ 'content-type': 'text/html' }) };
  const context = {
    URL, Response,
    self: { location: { origin: 'https://cockpit.example' }, clients: { claim: async () => {} }, addEventListener: (name, fn) => { handlers[name] = fn; } },
    caches: { open: async () => cache, keys: async () => ['other-app', 'aihead-cockpit-offline-v0', 'aihead-cockpit-offline-v1'], delete: async (key) => deleted.push(key) },
    fetch: async () => { if (offline) throw new Error('offline'); return response; },
  };
  vm.runInNewContext(source, context);
  let promise;
  handlers.install({ waitUntil: (p) => { promise = p; } });
  await promise;
  assert.deepEqual([...stored.keys()], ['/static/offline.html']);
  handlers.activate({ waitUntil: (p) => { promise = p; } });
  await promise;
  assert.deepEqual(deleted, ['aihead-cockpit-offline-v0']);
  function dispatch(url, method = 'GET', mode = 'navigate') {
    let result;
    handlers.fetch({ request: { url, method, mode }, respondWith: (p) => { result = p; } });
    return result;
  }
  for (const [url, method, mode] of [
    ['https://cockpit.example/api/events', 'GET', 'navigate'],
    ['https://cockpit.example/api/auth/logout', 'POST', 'cors'],
    ['https://cockpit.example/static/app.js', 'GET', 'cors'],
    ['https://cockpit.example/?token=secret', 'GET', 'navigate'],
    ['https://other.example/', 'GET', 'navigate'],
    ['wss://cockpit.example/api/terminal', 'GET', 'websocket'],
  ]) assert.equal(dispatch(url, method, mode), undefined);
  assert.equal(await dispatch('https://cockpit.example/'), response);
  offline = true;
  assert.equal(await dispatch('https://cockpit.example/'), response);
  assert.deepEqual([...stored.keys()], ['/static/offline.html']);
});

test('installation rejects an authentication or error response', async () => {
  let install;
  const context = {
    self: { addEventListener: (name, fn) => { if (name === 'install') install = fn; } },
    fetch: async () => ({ ok: false, type: 'basic', headers: new Headers() }),
    caches: { open: async () => { throw new Error('must not cache'); } },
  };
  vm.runInNewContext(source, context);
  let promise;
  install({ waitUntil: (p) => { promise = p; } });
  await assert.rejects(promise, /Offline page unavailable/);
});

const pwaSource = fs.readFileSync(path.join(__dirname, '../src/herdr_master/cockpit/static/pwa.js'), 'utf8');

test('pwa.js syncs --app-height on cold launch, lifecycle events, and visualViewport changes', () => {
  const docListeners = new Map();
  const winListeners = new Map();
  const vvListeners = new Map();
  const setProps = [];
  let roCallback = null;
  let observedNode = null;
  let registeredSw = null;

  const root = {
    clientHeight: 915,
    style: {
      setProperty(name, value) {
        setProps.push([name, value]);
      },
    },
  };
  const visualViewport = {
    height: 842.7,
    scale: 1,
    addEventListener(name, fn) {
      (vvListeners.get(name) || vvListeners.set(name, []).get(name)).push(fn);
    },
  };
  const windowObj = {
    isSecureContext: true,
    innerHeight: 915,
    visualViewport,
    addEventListener(name, fn) {
      (winListeners.get(name) || winListeners.set(name, []).get(name)).push(fn);
    },
  };
  const documentObj = {
    documentElement: root,
    visibilityState: 'visible',
    addEventListener(name, fn) {
      (docListeners.get(name) || docListeners.set(name, []).get(name)).push(fn);
    },
  };
  const context = {
    window: windowObj,
    document: documentObj,
    navigator: {
      serviceWorker: {
        register: async (url, opts) => {
          registeredSw = [url, opts];
        },
      },
    },
    requestAnimationFrame: () => 1,
    setTimeout: () => 1,
    clearTimeout: () => {},
    ResizeObserver: class {
      constructor(cb) { roCallback = cb; }
      observe(node) { observedNode = node; }
    },
  };

  vm.runInNewContext(pwaSource, context);

  assert.equal(registeredSw[0], '/sw.js');
  assert.equal(registeredSw[1].scope, '/');
  assert.equal(observedNode, root);
  assert.deepEqual(setProps.at(-1), ['--app-height', '842px']);
  for (const ev of ['DOMContentLoaded', 'visibilitychange']) {
    assert.ok(docListeners.has(ev), `expected document ${ev} listener`);
  }
  for (const ev of ['load', 'pageshow', 'orientationchange', 'resize']) {
    assert.ok(winListeners.has(ev), `expected window ${ev} listener`);
  }
  for (const ev of ['resize', 'scroll']) {
    assert.ok(vvListeners.has(ev), `expected visualViewport ${ev} listener`);
  }

  // Virtual keyboard opens: visualViewport shrinks while innerHeight stays larger.
  visualViewport.height = 460;
  for (const fn of vvListeners.get('resize')) fn();
  assert.deepEqual(setProps.at(-1), ['--app-height', '460px']);

  // Virtual keyboard closes and phone returns from background.
  visualViewport.height = 842;
  documentObj.visibilityState = 'visible';
  for (const fn of docListeners.get('visibilitychange')) fn();
  assert.deepEqual(setProps.at(-1), ['--app-height', '842px']);

  // ResizeObserver detects inset adjustment without orientationchange.
  windowObj.innerHeight = 820;
  roCallback();
  assert.deepEqual(setProps.at(-1), ['--app-height', '820px']);
});

test('worker notificationclick focuses existing cockpit window or opens /#inbox', async () => {
  const handlers = {};
  let focused = false;
  let posted = null;
  let openedUrl = null;
  let closed = false;
  const clientsList = [
    { url: 'https://cockpit.example/', focus: async () => { focused = true; }, postMessage: (msg) => { posted = msg; } },
  ];
  const context = {
    URL,
    self: {
      location: { origin: 'https://cockpit.example' },
      clients: {
        matchAll: async () => clientsList,
        openWindow: async (url) => { openedUrl = url; },
      },
      addEventListener: (name, fn) => { handlers[name] = fn; },
    },
  };
  vm.runInNewContext(source, context);
  let promise;
  handlers.notificationclick({
    notification: { close: () => { closed = true; } },
    waitUntil: (p) => { promise = p; },
  });
  await promise;
  assert.equal(closed, true);
  assert.equal(focused, true);
  assert.equal(posted?.type, 'inbox-notification-click');
  assert.equal(openedUrl, null);

  clientsList.length = 0;
  handlers.notificationclick({
    notification: { close: () => {} },
    waitUntil: (p) => { promise = p; },
  });
  await promise;
  assert.equal(openedUrl, 'https://cockpit.example/#inbox');
});
