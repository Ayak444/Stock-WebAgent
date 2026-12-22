// Cache only a dedicated public offline document.
// All API calls, login, charts and other navigations bypass the worker.
const version = 'market-offline-v2';
const fallback = '/static/offline.html';
self.addEventListener('install', event => {
  event.waitUntil(caches.open(version).then(cache => cache.add(new Request(fallback, {
    credentials:'omit', cache:'reload', redirect:'error'
  }))));
});
self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(names => Promise.all(
    names.filter(name => name.startsWith('market-offline-') && name !== version)
      .map(name => caches.delete(name))
  )).then(() => self.clients.claim()));
});
self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (req.mode !== 'navigate' || url.pathname !== '/') return;
  event.respondWith(fetch(req).catch(() => caches.open(version).then(cache => cache.match(fallback))));
});
