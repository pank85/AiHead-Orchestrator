const CACHE = 'aihead-cockpit-offline-v1';
const PREFIX = 'aihead-cockpit-offline-';
const OFFLINE = '/static/offline.html';

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const response = await fetch(OFFLINE, { cache: 'no-store', credentials: 'same-origin', redirect: 'error' });
    if (!response.ok || response.type !== 'basic' || !(response.headers.get('content-type') || '').startsWith('text/html')) {
      throw new Error('Offline page unavailable');
    }
    const cache = await caches.open(CACHE);
    await cache.put(OFFLINE, response);
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith(PREFIX) && key !== CACHE) await caches.delete(key);
    }
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== 'GET' || request.mode !== 'navigate' || url.origin !== self.location.origin || url.pathname !== '/' || url.search) return;
  event.respondWith((async () => {
    try {
      return await fetch(request);
    } catch {
      const cache = await caches.open(CACHE);
      return (await cache.match(OFFLINE)) || Response.error();
    }
  })());
});
