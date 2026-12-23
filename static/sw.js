// The only stored documents are the offline page and an anonymous public
// board. Never put a navigation, an authenticated request or an API in Cache.
const version = 'market-offline-v2';
const fallback = '/static/offline.html';
const boardVersion = 'market-public-board-v1';
const boardURL = new URL('/public-board.html', self.location.origin).href;
const boardTTL = 6 * 60 * 60 * 1000;

function boardRequest() {
  return new Request(boardURL, {
    credentials: 'omit', redirect: 'error', cache: 'no-store', mode: 'same-origin',
    headers: {'X-Board-Copy': '1'}
  });
}

function usableBoard(response) {
  if (!response || response.status !== 200 || response.url !== boardURL ||
      response.redirected || response.type !== 'basic') return false;
  const headers = response.headers;
  const age = Date.now() - Number(headers.get('X-Board-Time')) * 1000;
  return age >= 0 && age < boardTTL && headers.get('X-Board-Copy') === '1'
    && /^text\/html(?:;|$)/i.test(headers.get('Content-Type') || '')
    && !/private|no-store|no-cache/i.test(headers.get('Cache-Control') || '')
    && !(headers.get('Vary') || '').includes('*');
}

let pendingBoard;
async function saveBoard() {
  const request = boardRequest();
  const response = await fetch(request, {signal: AbortSignal.timeout(30000)});
  if (usableBoard(response)) {
    const cache = await caches.open(boardVersion);
    await cache.put(request, response);
  }
}

// A fresh dashboard or a successful revalidation asks us to refresh the
// dedicated copy. Message senders cannot supply a URL, body or credentials.
self.addEventListener('message', event => {
  if (event.data !== 'refresh-public-board') return;
  if (!pendingBoard) {
    pendingBoard = saveBoard().catch(() => {}).finally(() => { pendingBoard = null; });
  }
  event.waitUntil(pendingBoard);
});

self.addEventListener('install', event => {
  event.waitUntil(caches.open(version).then(cache => cache.add(new Request(fallback, {
    credentials:'omit', cache:'reload', redirect:'error'
  }))));
});
self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(names => Promise.all(
    names.filter(name => (name.startsWith('market-offline-') && name !== version)
      || (name.startsWith('market-public-board-') && name !== boardVersion))
      .map(name => caches.delete(name))
  )).then(() => self.clients.claim()));
});

async function homeNavigation(req) {
  try {
    const cache = await caches.open(boardVersion);
    const request = boardRequest();
    const copy = await cache.match(request);
    if (usableBoard(copy)) return copy;
    if (copy) await cache.delete(request);
  } catch (_) {
    // Storage is optional. Always allow the usual navigation if unavailable.
  }
  return fetch(req).catch(() => caches.open(version).then(cache => cache.match(fallback)));
}

self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET' || req.mode !== 'navigate') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin || url.pathname !== '/' || url.search) return;
  event.respondWith(homeNavigation(req));
});
