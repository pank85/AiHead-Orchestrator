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
